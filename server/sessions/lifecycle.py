"""A session's life: create, archive, unarchive, import, delete, evict.

One slice of `SessionManager`, which was a single 4,017-line class with 84
methods (docs/post-mortems/2026-09-25-polish-pass.md). Split by responsibility; the
methods are unchanged and still reached through one `session_manager` object,
so no call site moved.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from concurrent.futures import Future
from contextlib import asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import TypeAdapter

from ..aio import complete_cleanup
from ..app_writers import EXIT_MESSAGE, input_key
from ..attachments import AttachmentRecord, save_upload
from ..config import settings
from ..conversation_handoff import (
    ConversationHandoffAuthorityChanged,
    ConversationHandoffNotRetired,
    HandoffVerification,
    build_handoff_draft,
    require_handoff_source,
)
from ..credential_bindings import validate_credential_binding
from ..db.applications import ApplicationDeleting, application_deletion_blocks_session
from ..db.base import ConfigurationGuard, DatabaseBusy
from ..db.forks import RestoreTarget
from ..db.schedules import ScheduleFire, ScheduleFireDeletionPending
from ..db.sessions import prepare_imported_message_rows, transcript_result_content
from ..db.users import owner_is_available as owner_is_available_in_transaction
from ..fork_git import WorktreeChanged, require_rewind_worktree
from ..harness import get_harness, model_settings
from ..knowledge import KnowledgeContext, OwnedTaskContext, receive_return
from ..models import (
    DispatchState,
    MessageContent,
    MessageRole,
    SessionArchiveFailureStage,
    SessionArchiveResult,
    SessionDefaultsSource,
    SessionDetail,
    SessionInfo,
    SessionPresence,
    SessionRestoreRequest,
    SessionRestoreStatus,
)
from ..runtime_record_reads import (
    RuntimeRecordError,
    SavedToolContext,
    acp_steer_link,
    bound_activity_content,
    history_message,
)
from ..session_operations import ConversationHandoffSource
from ..submission_models import acp_history_observation
from ..users import owner_is_available
from ..workspace import WorkspaceError, confine, decode_extra_roots
from .base import (
    _BACKEND_RETIRE_TIMEOUT,
    ForkError,
    Session,
    SessionManagerBase,
    _session_from_row,
    logger,
    resolve_working_dir,
    rewind_restore_marker,
)
from .configuration import (
    SessionConfigurationConflict,
    SessionConfigurationError,
    configuration_snapshot,
    validate_session_settings,
    validate_session_tool_policy,
)
from .handoff import TICKET_BATCH_RETURN_STATES
from .owner import SessionOwner, SessionOwnerUnavailable
from .owner_runtime import (
    AutoArchive,
    CloseExecution,
    ReleaseApplication,
    ReleaseArchive,
    ReserveFork,
)
from .presentation import session_info
from .restoration import RestoreOperation, RestoreRefused
from .runtime_types import (
    SessionAdmissionBusy,
    SessionAdmissionClosed,
)
from .schedule_fires import settle_original_fire
from .submission import ReturnRefused

if TYPE_CHECKING:
    from ..database import Database

# The window an archived open returns, matching the live one in
# `routers/sessions.MESSAGE_WINDOW`. Declared here rather than imported to keep
# the slice free of a router import; the read-only manage view pages back
# through the same `…/messages` cursor.
_ARCHIVED_MESSAGE_WINDOW = 200
_IMPORT_MESSAGES_JSON = TypeAdapter(Sequence[MessageContent])


def _imported_tool_input(message: MessageContent, *, typed_backend: str | None) -> dict[str, Any] | None:
    # Request, replay and result readers interpret these keys on history rows.
    # Other rows can carry tool arguments with the same names.
    if not message.tool_input:
        return message.tool_input
    if message.type == "result":
        reserved = {"ticket_supplement_receipt"}
        if typed_backend is not None and message.terminal_request_id is not None:
            reserved.update(("copied_compact", "imported_compact"))
    elif message.type == "text" and message.role == MessageRole.user:
        reserved = {"request_context", "handoff_id", "handoff_withdrawn", "copied_input"}
        try:
            observation = acp_history_observation(message.tool_input)
        except ValueError:
            raise RuntimeRecordError("invalid_acp_history_observation") from None
        if observation is not None and typed_backend != "antigravity-cli":
            reserved.add("acp_history_observation")
    elif message.type == "text" and message.role == MessageRole.assistant:
        reserved = {"handoff_withdrawn"}
    else:
        return message.tool_input
    fields = {key: value for key, value in message.tool_input.items() if key not in reserved}
    if (typed_backend == "antigravity-cli" and message.type == "text" and message.role == MessageRole.user
            and message.seq is not None and (link := acp_steer_link(message.seq, message.tool_input)) is not None):
        if not link.member_id_valid:
            raise RuntimeRecordError("invalid_acp_group_member")
        if link.input_ids:
            # Keep the member's identity in the historical link. Execution
            # readers only use the request context and receipts removed above.
            fields["native_steer_group"] = {**fields["native_steer_group"], "input_id": next(iter(link.input_ids))}
    return fields or None


class SessionArchiveFailed(RuntimeError):
    """Archival committed; a later business step failed with these known facts."""

    def __init__(self, result: SessionArchiveResult):
        super().__init__(result.message)
        self.result = result


class AgentLifecycleConflict(ValueError):
    """A competing Agent lifecycle command owns settlement."""


class _ArchivePreflightRefused(AgentLifecycleConflict):
    """This archive has not handed any session to retirement."""


@dataclass(eq=False)
class _AgentArchiveReservation:
    """A closed original Session stays reserved for the same Agent's retry."""
    agent_id: str
    closed: bool = False


_RESTORES_PER_ACCOUNT = 4096
_RESTORES_PER_GENERATION = 16384


class LifecycleMixin(SessionManagerBase):

    async def save_attachment_upload(
        self, session: Session, *, user_id: str, filename: str, content: bytes, declared_mime: str | None,
    ) -> AttachmentRecord | None:
        """Publish an uploaded file only for its original live session and account."""
        db = self.input_database()
        async with db.transaction(write=False) as tx:
            account_available = await owner_is_available_in_transaction(tx, user_id)
            app_deleting = await application_deletion_blocks_session(tx, session.id)

        # Transaction exit releases the main DB writer lock without yielding
        # after the last driver wait. The final live check and file write stay
        # in the same event loop step, with file I/O outside the SQL deadline.
        if not account_available or self.get_session(session.id, user_id) is not session:
            return None
        owner = self._session_owners.get(id(session))
        if (app_deleting or self._admission_closed or session._admission_closed
                or session._archive_reservation is not None or self.session_deleting(session.id)
                or (owner is not None and owner.failed)):
            raise SessionAdmissionClosed("Session is closed for attachment uploads")
        return save_upload(session.id, filename, content, declared_mime, user_id=user_id)

    async def _close_original_execution(self, owner: SessionOwner, command: CloseExecution) -> bool:
        """Close through the original writer, or join its Manager handoff.

        Failed resource cleanup is separate from publisher drain: a subscriber
        may itself be waiting for this close. No replacement Owner is installed.
        """
        try:
            if not owner.failed:
                return await owner.call_runtime(command)
        except SessionOwnerUnavailable:
            if command.only_empty_application is not None:
                return False
            if not owner.failed:
                raise
        if command.only_empty_application is not None:
            return False  # A failed writer cannot certify this conditional close.
        async with asyncio.timeout(_BACKEND_RETIRE_TIMEOUT):
            retirement = await self._failed_owner_retirement(owner)
            if retirement is None:
                raise SessionOwnerUnavailable("Original Session resource cleanup is unavailable")
            session = owner.session
            if (session._forking and command.reason in {"archived", "deleted", "application_deleted"}
                    or command.reason in {"deleted", "application_deleted"} and session._archive_reservation is not None):
                raise ForkError("A fork or archive is still using this session; retry deletion when it completes",
                                reason="session_lifecycle_busy", status_code=409)
            if command.only_request_id is not None or command.may_close is not None:
                await self._join_session_owner_commands(session)
                if not owner.runtime.can_close_request(command):
                    return False
            if command.reservation is not None:
                if (session._archive_reservation not in {None, command.reservation}
                        or self.session_deleting(session.id)):
                    raise ValueError(f"Session {session.id} is already being archived or deleted")
                session._archive_reservation = command.reservation
            await asyncio.shield(retirement)
            if self.db:
                self.db.health.require_healthy()
        return True

    async def retire_application_writers(self, session_ids: list[str]) -> None:
        from ..bg_tasks import bg_task_manager

        # Close every original Session before draining sources that may return
        # to another captured Session. Archived histories stay unloaded.
        captured = [self.sessions[sid] for sid in session_ids if sid in self.sessions]

        async def close(session: Session) -> None:
            owner = self._session_owners.get(id(session)) or self._session_owner(session)
            await self._close_original_execution(owner, CloseExecution("application_deleted"))

        results = await asyncio.gather(*(close(session) for session in captured), return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
        for session in captured:
            await self.await_session_execution(session.id, timeout=_BACKEND_RETIRE_TIMEOUT)
            await self._join_session_owner_commands(session)
            # A terminal subscriber can itself be deleting the App. Once the
            # original execution has retired, release its holder independently
            # of publication. Background work and rewinds own separate barriers.
            owner = self._session_owners.get(id(session))
            if owner is None or owner.failed:
                continue
            execution = owner.runtime.current
            if execution is None or not execution.retired.done():
                continue
            release = owner.runtime.release_retired_writer(execution)
            if release is not None:
                await asyncio.shield(release)
        if bg_task_manager._db is self.db:
            bg_task_manager.require_delegated_account_tasks_finished(set(session_ids))
        for sid in session_ids:
            await self.retire_application_session_work(sid)

    async def release_application_writers(self, session_ids: list[str], *, rewind_updates: set[str]) -> None:
        for sid in dict.fromkeys([*session_ids, *rewind_updates]):
            async with self._session_lifecycle_lock(sid):
                session = self.sessions.get(sid)
                if session is None:
                    await self._reload_released_rewind(sid, binding_released=sid in rewind_updates)
                    continue
                owner = self._session_owners.get(id(session))
                if owner is None:
                    # A file-cleanup retry can finish after startup without
                    # ever creating an Owner for the closed builder.
                    self._release_application_admission(session, binding_released=sid in rewind_updates)
                elif not owner.failed:
                    await owner.call_runtime(ReleaseApplication(sid in rewind_updates))
                self.reopen_application_session_work(session.id)

    async def _reload_released_rewind(self, session_id: str, *, binding_released: bool) -> Session | None:
        db = self.input_database()
        while True:
            try:
                rows = await db.load_sessions(session_id=session_id)
                if not rows or rows[0]["fork_status"] != "ready":
                    return None
                agent_id = rows[0]["agent_id"]
                async with self.agent_operation(agent_id, creates_session=False):
                    await db.require_application_session_writable(session_id)
                    original = _session_from_row(rows[0])
                    metadata = json.loads(original.fork_metadata or "{}")
                    marker = rewind_restore_marker(metadata) if isinstance(metadata, dict) else None
                    message_state = await db.message_sequence_state(session_id)
                    has_inputs = await db.session_has_inputs(session_id)
                    if marker is None and not binding_released:
                        return None
                    target = RestoreTarget.from_row(rows[0])
                    settled = await self._settle_rewind_restore(db, session_id, target, marker) if marker is not None else None

                    async def register(
                        expected_agent: str | None = agent_id, sequence_state: tuple[int, int, int] = message_state,
                        expected: RestoreTarget | None = target if settled is not None else None,
                        confirmed: str | None = settled,
                    ) -> Session | None:
                        async with db.configuration_lock:
                            current = await db.load_session_for_restore(
                                session_id, None, expected, confirmed,
                            )
                            if (current is None or current["archived"] or current["fork_status"] != "ready"
                                    or current["agent_id"] != expected_agent):
                                return None
                            session = _session_from_row(current)
                            require_rewind_worktree(session.working_dir, session.rewind_binding)
                            session.restore_message_state(*sequence_state)
                            self.sessions[session_id] = session
                            self._unavailable_rewind_archives.discard(session_id)
                            self.reopen_application_session_work(session_id)
                            return session

                    session = await self._register_settled_rewind(db, session_id, settled, target, register)
                    if session is None:
                        return None
                    await self._publish_lifecycle({
                        "type": "session_unarchived", "session_id": session.id, "name": session.name,
                        "session": session_info(session, has_inputs=has_inputs).model_dump(mode="json"),
                        "dispatch_state": self._session_dispatch_snapshot(session),
                    }, user_id=session.user_id)
                    return session
            except DatabaseBusy:
                await asyncio.sleep(0.05)
            except (ApplicationDeleting, SessionAdmissionClosed, WorktreeChanged, json.JSONDecodeError):
                return None

    async def _register_settled_rewind[T](
        self, db: Database, session_id: str, metadata: str | None, target: RestoreTarget,
        register: Callable[[], Awaitable[T]],
    ) -> T:
        try:
            return await self._retry_rewind_restore(register)
        except (WorktreeChanged, ApplicationDeleting):
            if metadata is None or await self._retry_rewind_restore(
                lambda: db.rearchive_confirmed_bound_restore(session_id, metadata, target),
            ):
                raise
        # Application cleanup can detach the worktree after this restore's
        # commit. A missed compensation must be reconciled on the new row.
        return await self._retry_rewind_restore(register)

    def _release_application_admission(self, session: Session, *, binding_released: bool) -> None:
        if (self.sessions.get(session.id) is session and session._archive_reservation is None
                and not self.session_deleting(session.id)):
            if binding_released:
                session.rewind_binding = None
            session._admission_closed = False

    async def retire_application_session_work(self, session_id: str) -> None:
        """Retire independent writers before their session relationship can vanish.

        Original owners retain startup and failed-cleanup handles. This method
        runs outside SessionOwner; no Owner waits for another Owner's work.
        """
        from ..bg_tasks import bg_task_manager
        from ..delegations import delegation_manager

        self._close_independent_session_work(session_id)
        if delegation_manager.db is self.db:
            await delegation_manager.retire_session(session_id)
        if bg_task_manager._db is self.db:
            await bg_task_manager.retire_session(session_id)

    def _close_independent_session_work(self, session_id: str, *, permanent: bool = False) -> None:
        from ..bg_tasks import bg_task_manager
        from ..delegations import delegation_manager

        if bg_task_manager._db is self.db:
            bg_task_manager.close_session(session_id)
        if delegation_manager.db is self.db:
            delegation_manager.close_session(session_id, permanent=permanent)

    async def _retire_application_history(self, session: Session) -> None:
        if session.app_id is None and self.db is not None:
            session.app_id = await self.db.retain_application_session_owner(session.id)
        if session.app_id is not None:
            await self.retire_application_session_work(session.id)

    def reopen_application_session_work(self, session_id: str) -> None:
        from ..bg_tasks import bg_task_manager
        from ..delegations import delegation_manager

        if self.session_deleting(session_id) or session_id not in self.sessions:
            return
        if bg_task_manager._db is self.db:
            bg_task_manager.reopen_session(session_id)
        if delegation_manager.db is self.db:
            delegation_manager.reopen_session(session_id)

    def _session_lifecycle_lock(self, session_id: str) -> asyncio.BoundedSemaphore:
        lock = self._session_lifecycle_locks.get(session_id)
        if lock is None:
            lock = asyncio.BoundedSemaphore(1)
            self._session_lifecycle_locks[session_id] = lock
        return lock

    @contextmanager
    def _session_deletion_preflight(self, session_id: str) -> Iterator[None]:
        """Publish the authorized preflight under the session lifecycle lock."""
        finished = self._session_deletion_preflights[session_id] = asyncio.Event()
        try:
            yield
        finally:
            del self._session_deletion_preflights[session_id]
            finished.set()

    async def await_session_deletion_preflight(self, session_id: str) -> None:
        """Let queued resource creation observe the original deletion decision."""
        while (preflight := self._session_deletion_preflights.get(session_id)) is not None:
            await preflight.wait()

    @asynccontextmanager
    async def agent_binding_admission(self, agent_id: str, user_id: str | None) -> AsyncIterator[Future[None]]:
        """Retirement cancels queued writes and joins only publications that won the race."""
        binding: Future[None] = Future()
        async with self._agent_lifecycle_lock:
            change = self._agent_lifecycle_tasks.get(agent_id)
            if agent_id in self._closed_agents or (change and change[0] == "delete"):
                raise SessionAdmissionClosed("Agent admission is closed")
            agent = await self.input_database().get_agent_identity(agent_id, user_id)
            if agent is None or agent["user_id"] != user_id or agent["archived"]:
                raise SessionAdmissionClosed("Agent not found or archived")
            bindings = self._agent_bindings.setdefault(agent_id, set())
            bindings.add(binding)
        try:
            yield binding
        finally:
            bindings.discard(binding)
            if not bindings and self._agent_bindings.get(agent_id) is bindings:
                del self._agent_bindings[agent_id]

    async def require_active_agent(self, agent_id: str | None) -> None:
        if agent_id in self._closed_agents:
            raise SessionAdmissionClosed("Agent admission is closed")
        if self.db is None:
            return
        agent = await self.db.get_agent_identity(agent_id) if agent_id is not None else None
        if agent is None or agent["archived"]:
            raise SessionAdmissionClosed("Agent not found or archived")
        if not await owner_is_available(self.db, agent["user_id"]):
            raise SessionAdmissionClosed("Account is unavailable")
        if agent_id in self._closed_agents:
            raise SessionAdmissionClosed("Agent admission is closed")

    @asynccontextmanager
    async def agent_operation(self, agent_id: str | None, *, creates_session: bool = True,
                              wait_for_lifecycle: bool = True) -> AsyncIterator[None]:
        """Reserve agent work; archive and deletion join it outside the lock.

        Only work that can create a session competes with hard deletion. An
        existing session already prevents the delete in SQLite.

        Global turn admission is checked by start_message, which also records
        a refused application/delegation attempt. Session restoration must
        remain available to confirm earlier receipts during shutdown recovery.
        """
        if not wait_for_lifecycle and self._agent_lifecycle_lock.locked():
            raise SessionAdmissionBusy("Original agent lifecycle is busy")
        async with self._agent_lifecycle_lock:
            change = self._agent_lifecycle_tasks.get(agent_id) if agent_id is not None else None
            if creates_session and change is not None and change[0] == "delete":
                raise SessionAdmissionClosed("Agent admission is closed during hard deletion")
            await self.require_active_agent(agent_id)
            completion = asyncio.get_running_loop().create_future()
            owners = self._agent_operations.setdefault(agent_id, set())
            owners.add(completion)
        try:
            yield
        finally:
            owners.discard(completion)
            completion.set_result(None)

    async def _run_agent_operation[T](
        self, agent_id: str | None, command: Callable[[], Awaitable[T]], *, creates_session: bool = True,
        wait_for_lifecycle: bool = True,
    ) -> T:
        """Keep the original lifecycle command alive when its waiter leaves."""
        async def run() -> T:
            async with self.agent_operation(agent_id, creates_session=creates_session, wait_for_lifecycle=wait_for_lifecycle):
                return await command()

        task = asyncio.create_task(run(), name=f"agent-operation-{agent_id}")
        self._own_task(task)
        return await asyncio.shield(task)

    @asynccontextmanager
    async def _retirement_operation(
        self, agent_id: str | None, *, only_request_id: str | None = None,
    ) -> AsyncIterator[None]:
        """Register cleanup without requiring the retired agent to stay open.

        Wiki shutdown closes a captured request after transition starts. That
        exact request is still checked by _retire_archived_session; an external
        archive or delete has no such cleanup authority.
        """
        async with self._agent_lifecycle_lock:
            completion = asyncio.get_running_loop().create_future()
            owners = self._agent_operations.setdefault(agent_id, set())
            owners.add(completion)
        try:
            yield
        finally:
            owners.discard(completion)
            completion.set_result(None)

    async def archive_agent(
        self, agent_id: str, *, user_id: str | None = None,
        notify: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        return await self._change_agent_lifecycle(agent_id, user_id, "archive", notify)

    async def unarchive_agent(
        self, agent_id: str, user_id: str | None, *,
        notify: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        return await self._change_agent_lifecycle(agent_id, user_id, "restore", notify)

    async def delete_agent(
        self, agent_id: str, user_id: str | None, *,
        notify: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        await self._change_agent_lifecycle(agent_id, user_id, "delete", notify)

    async def _change_agent_lifecycle(
        self, agent_id: str, user_id: str | None, action: Literal["archive", "restore", "delete"],
        notify: Callable[[dict[str, Any]], Awaitable[None]] | None,
    ) -> dict[str, Any]:
        """Own an Agent transition until its effects and notification settle."""
        from ..agent_manager import AgentError, AgentManager

        db = self.input_database()
        manager = AgentManager(db)
        if user_id is None and (notify is not None or action == "delete"):
            raise AgentError("Agent not found")

        def reopen() -> None:
            db.health.require_healthy()
            self._closed_agents.discard(agent_id)
            for owner in self._session_owners.values():
                if owner.session.agent_id == agent_id and owner.session._pending_queue:
                    owner.wake()

        async def finish(pending: tuple[asyncio.Future[None], ...]) -> dict[str, Any]:
            try:
                if pending:
                    await asyncio.gather(*(asyncio.shield(item) for item in pending))
                if action == "archive":
                    try:
                        if self._schedule_runner is not None:
                            try:
                                await self._schedule_runner.suspend_agent(agent_id)
                            except DatabaseBusy as error:
                                raise _ArchivePreflightRefused("Schedule suspension is busy; retry Agent archive") from error
                        await self.evict_agent_sessions(agent_id)
                    except _ArchivePreflightRefused:
                        # A fresh refusal cannot clear a previous attempt's
                        # unconfirmed retirement, even on the same Agent.
                        db.health.require_healthy()
                        if not already_closed:
                            if self._schedule_runner is None:
                                reopen()
                            else:
                                await self._schedule_runner.resume_after_archive_refusal(agent_id, reopen)
                        raise
                    await manager.archive_agent(agent_id, user_id=user_id)
                    result = await manager.get_agent(agent_id, user_id)
                    if result is None:
                        raise AgentError("Agent not found")
                elif action == "restore":
                    # Queue restores before the shared, fail-fast memory mutation.
                    async with self._agent_restore_lock:
                        result = await manager.unarchive_agent(agent_id, user_id)
                    self._closed_agents.discard(agent_id)
                    if self._schedule_runner is not None:
                        await self._schedule_runner.restore_agent(agent_id)
                else:
                    result = await manager.delete_agent(agent_id, user_id=user_id)
                    self._closed_agents.discard(agent_id)
                try:
                    if notify is not None:
                        await notify(result)
                finally:
                    if action == "delete" and self._schedule_runner is not None:
                        try:
                            await self._schedule_runner.remove_deleted_agent_schedules(agent_id)
                        except Exception:
                            logger.exception("Could not clear registrations for deleted Agent %s", agent_id)
                return result
            finally:
                self._agent_lifecycle_tasks.pop(agent_id)

        async with self._agent_lifecycle_lock:
            db.health.require_healthy()
            existing = self._agent_lifecycle_tasks.get(agent_id)
            if existing is not None and action == existing[0] == "delete":
                _, task, owner = existing
                if user_id != owner:
                    raise AgentError("Agent not found")
            else:
                agent = await manager.get_agent(agent_id, user_id)
                if agent is None or (action == "restore" and agent["user_id"] != user_id):
                    raise AgentError("Agent not found")
                if agent["is_system"] and action != "restore":
                    verb = "archived" if action == "archive" else "deleted"
                    raise AgentError(f"The Default Agent cannot be {verb}")
                if agent["deletion_pending"] and action != "delete":
                    raise AgentLifecycleConflict("Agent deletion is unfinished; retry deletion")
                existing = self._agent_lifecycle_tasks.get(agent_id)
                if existing is not None:
                    kind, task, _ = existing
                    if action == "restore" and kind == "archive":
                        raise AgentLifecycleConflict("Agent archive retirement is not confirmed")
                    if kind != action:
                        raise AgentLifecycleConflict(f"Agent {kind} is still in progress; retry")
                else:
                    if action == "restore" and agent_id in self._closed_agents and not agent["archived"]:
                        # A failed archive can retain an unresolved writer.
                        raise ValueError("Agent archive retirement is not confirmed")
                    already_closed = agent_id in self._closed_agents or agent["archived"]
                    if action == "archive" or (action == "restore" and agent["archived"]):
                        self._closed_agents.add(agent_id)
                    pending = tuple(self._agent_operations.get(agent_id, ())) if action != "restore" else ()
                    if action in ("archive", "delete"):
                        admission = self._agent_admissions.pop(agent_id, None)
                        if admission is not None:
                            admission.set()
                        pending += tuple(
                            asyncio.wrap_future(binding) for binding in self._agent_bindings.get(agent_id, ())
                            if not binding.cancel()
                        )
                    task = asyncio.create_task(finish(pending), name=f"{action}-agent-{agent_id}")
                    self._agent_lifecycle_tasks[agent_id] = (action, task, agent["user_id"])
                    self._own_task(task)
        return await asyncio.shield(task)

    async def _owner_extra_roots(self, user_id: str | None) -> list[str]:
        """The additional paths this account may work in (§6).

        A single-box affordance: the first user develops Octopus itself at a
        path outside any workspace, and moving that repository is not something
        accounts should force. Empty for everyone in the cloud version.
        """
        if not user_id or not self.db:
            return []
        user = await self.db.get_user(user_id)
        return decode_extra_roots((user or {}).get("extra_roots"))

    async def create_session(
        self, agent_id: str | None, name: str | None = None,
        working_dir: str | None = None, credential_id: str | None = None,
        origin: str = "user", backend: str | None = None,
        parent_session_id: str | None = None, delegation_request: str | None = None,
        app_id: str | None = None,
        *, model: str | None = None, reasoning_effort: str | None = None, service_tier: str | None = None,
        defaults_source: SessionDefaultsSource | None = None, validate_models: bool = False,
        bearer: str | None = None, handoff_source: ConversationHandoffSource | None = None,
    ) -> Session:
        db = self.input_database()
        async def read_candidate() -> tuple[Session, dict[str, Any] | None]:
            try:
                candidate, agent = await self._new_session_candidate(
                    agent_id, name or None, working_dir, credential_id, origin, backend,
                    parent_session_id, delegation_request, app_id, model=model,
                    reasoning_effort=reasoning_effort, service_tier=service_tier,
                )
            except WorkspaceError as error:
                if handoff_source is not None:
                    raise ConversationHandoffAuthorityChanged() from error
                raise
            if defaults_source is not None:
                if candidate.backend != "antigravity-cli":
                    raise SessionConfigurationError("Select Agent defaults or host defaults for Antigravity.")
                candidate.defaults_source = defaults_source
            return candidate, agent

        explicit_controls = validate_models or any(value is not None for value in (model, reasoning_effort, service_tier))
        preflight = explicit_controls or (bearer is not None and backend in (None, "antigravity-cli"))
        snapshot = None
        preflight_error = None
        verify_evidence = None
        if preflight:
            admission = self._agent_admissions.setdefault(agent_id, asyncio.Event())

            async def require_active() -> None:
                await self.require_active_agent(agent_id)

            def check_active() -> None:
                change = self._agent_lifecycle_tasks.get(agent_id) if agent_id is not None else None
                if admission.is_set() or agent_id in self._closed_agents or (change is not None and change[0] == "delete"):
                    raise SessionAdmissionClosed("Agent admission is closed")

            await require_active()
            check_active()
            candidate, agent = await read_candidate()
            if explicit_controls or candidate.backend == "antigravity-cli":
                if handoff_source is not None:
                    async with db.transaction(write=False) as tx:
                        await require_handoff_source(tx, handoff_source, candidate.user_id, candidate.working_dir)
                snapshot = configuration_snapshot(candidate, agent)
                try:
                    verify_evidence = await validate_session_settings(
                        db, candidate, agent, bearer=bearer,
                        require_live=model_settings.ModelAdmission(("Agent", agent_id, admission), check_active, require_active),
                    )
                except ValueError as error:
                    preflight_error = error

        async def checked_candidate() -> tuple[Session, dict[str, Any] | None]:
            session, agent = await read_candidate()
            if snapshot is not None and snapshot != configuration_snapshot(session, agent):
                raise SessionConfigurationConflict()
            if snapshot is None and preflight and session.backend == "antigravity-cli":
                raise SessionConfigurationConflict()
            if preflight_error is not None:
                raise preflight_error
            return session, agent

        async def create() -> Session:
            reviewed = handoff_source
            if handoff_source is not None:
                from .agy_history import verify_reserved_acp_history

                async with db.configuration_lock:
                    destination, agent = await checked_candidate()
                    credential = model_settings.effective_settings(destination, agent)["credential_id"]
                    await validate_credential_binding(db, credential, destination.backend, destination.user_id)
                    if verify_evidence is not None:
                        verify_evidence.check()
                async with db.transaction(write=False) as tx:
                    snapshot_source = await require_handoff_source(tx, handoff_source, destination.user_id,
                                                                   destination.working_dir)
                original = self.get_session(handoff_source.session_id, destination.user_id)
                if original is not None and snapshot_source.backend == "antigravity-cli" and snapshot_source.native_id:
                    try:
                        owner = self._session_owner(original)
                        source_configuration = await owner.call_runtime(ReserveFork(True))
                    except (ForkError, SessionOwnerUnavailable):
                        pass  # The draft still reports saved uncertainty while the source is busy.
                    else:
                        try:
                            verification = HandoffVerification(snapshot_source, destination.user_id)
                            async with db.transaction(write=False) as tx:
                                await verification.recheck(tx)
                            await verify_reserved_acp_history(
                                self, owner, source_configuration, snapshot_source.through_seq, handoff=verification,
                            )
                            reviewed = verification.snapshot.source
                        except ForkError as error:
                            raise ConversationHandoffNotRetired() from error
                        finally:
                            await self._release_session_reservation(owner, ReserveFork(False))
            async with db.configuration_lock:
                session, agent = await checked_candidate()
                if reviewed is not None:
                    async with db.transaction(write=False) as tx:
                        source = await require_handoff_source(tx, reviewed, session.user_id, session.working_dir)
                        draft = await build_handoff_draft(tx, self, source)
                    session.fork_metadata = json.dumps({
                        "prefilled_prompt": draft.prompt, "handoff_source": reviewed.model_dump(),
                        **({"acp_history_unverified": draft.acp_history_unverified}
                           if draft.acp_history_unverified is not None else {}),
                    })
                return await self._finalize_session_creation(
                    session, agent, persist=True, verify_evidence=verify_evidence, handoff_source=reviewed,
                )

        return await self._run_agent_operation(agent_id, create)

    async def _create_session(
        self, agent_id: str | None, name: str | None = None, working_dir: str | None = None,
        credential_id: str | None = None, origin: str = "user", backend: str | None = None,
        parent_session_id: str | None = None, delegation_request: str | None = None,
        app_id: str | None = None, *, persist: bool = True, defaults_source: SessionDefaultsSource | None = None,
        model: str | None = None, reasoning_effort: str | None = None, service_tier: str | None = None,
        session_id: str | None = None, archive_source: str | None = None,
    ) -> Session:
        session, agent = await self._new_session_candidate(
            agent_id, name, working_dir, credential_id, origin, backend, parent_session_id, delegation_request,
            app_id, defaults_source=defaults_source, model=model, reasoning_effort=reasoning_effort,
            service_tier=service_tier, session_id=session_id,
        )
        return await self._finalize_session_creation(session, agent, persist=persist, archive_source=archive_source)

    async def _new_session_candidate(
        self,
        agent_id: str | None,
        name: str | None = None,
        working_dir: str | None = None,
        credential_id: str | None = None,
        origin: str = "user",
        backend: str | None = None,
        parent_session_id: str | None = None,
        delegation_request: str | None = None,
        app_id: str | None = None,
        *, defaults_source: SessionDefaultsSource | None = None,
        model: str | None = None, reasoning_effort: str | None = None, service_tier: str | None = None,
        session_id: str | None = None,
    ) -> tuple[Session, dict[str, Any] | None]:
        """Resolve a conversation thread owned by `agent_id`.

        A session is *an instance of talking to an agent* (agent-refactor.md
        §5.2). Refuses a missing/unknown agent. `working_dir` defaults to
        `settings.default_working_dir` — agents are not path-aware. `name`
        defaults to a generated "{agent} — {timestamp}" label.

        `parent_session_id` + `delegation_request` are set together for
        agent-to-agent delegation children (agent-collaboration.md §4.1):
        the child carries a pointer back to the parent session and a
        verbatim copy of the original delegation prompt for UI display.
        """
        if not agent_id:
            raise ValueError("agent_id is required to create a session")
        agent = await self.db.get_agent(agent_id) if self.db else None
        if self.db and agent is None:
            raise ValueError(f"Agent {agent_id} not found")
        agent_backend = (agent or {}).get("backend") or settings.default_backend
        backend = backend or agent_backend
        get_harness(backend)  # Reject unknown kinds rather than a silent fallback.
        if defaults_source is None and backend != agent_backend:
            validate_session_tool_policy(backend, agent)

        if name is None:
            label = (agent or {}).get("name", "Agent")
            stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M")
            name = f"{label} — {stamp}"

        owner_id = (agent or {}).get("user_id")
        extra_roots = await self._owner_extra_roots(owner_id)
        sid = session_id or uuid.uuid4().hex[:12]
        session = Session(
            id=sid,
            name=name,
            # Confined to the owner's workspace (multi-tenancy.md §6), then
            # frozen absolute as it always was — in that order, because a path
            # that escapes must be refused before it is stored, not after.
            working_dir=resolve_working_dir(
                confine(working_dir, user_id=owner_id, extra_roots=extra_roots)
            ),
            credential_id=credential_id or None,
            agent_id=agent_id,
            origin=origin,
            backend=backend,
            defaults_source=defaults_source or ("agent" if backend == agent_backend else "backend"),
            model=(model.strip() or None) if model is not None else None,
            reasoning_effort=reasoning_effort,
            service_tier=service_tier,
            parent_session_id=parent_session_id,
            delegation_request=delegation_request,
            app_id=app_id,
            # A conversation belongs to whoever owns the agent having it
            # (multi-tenancy.md §5). Derived rather than passed in, so every
            # path that creates a session — a route, a schedule firing, a
            # delegation, an application build — gets the owner right without
            # each of them having to remember. Persistent business admission
            # requires that agent's current account.
            user_id=owner_id,
        )
        return session, agent

    async def _finalize_session_creation(
        self, session: Session, agent: dict[str, Any] | None, *, persist: bool,
        verify_evidence: ConfigurationGuard | None = None,
        handoff_source: ConversationHandoffSource | None = None,
        archive_source: str | None = None,
    ) -> Session:
        if self.db:
            credential = model_settings.effective_settings(session, agent)["credential_id"]
            await validate_credential_binding(self.db, credential, session.backend, session.user_id)
        if self.db and persist:
            await self.db.save_session(
                session_id=session.id,
                name=session.name,
                working_dir=session.working_dir,
                created_at=session.created_at,
                claude_session_id=session.claude_session_id,
                credential_id=session.credential_id,
                agent_id=session.agent_id,
                origin=session.origin,
                backend=session.backend,
                parent_session_id=session.parent_session_id,
                delegation_request=session.delegation_request,
                app_id=session.app_id,
                user_id=session.user_id,
                defaults_source=session.defaults_source,
                model=session.model, reasoning_effort=session.reasoning_effort, service_tier=session.service_tier,
                verify_configuration=verify_evidence,
                fork_metadata=session.fork_metadata,
                handoff_source=handoff_source,
                archive_source=archive_source,
            )
        if persist:
            self.sessions[session.id] = session
        return session

    async def import_session(
        self, name: str, working_dir: str | None = None,
        claude_session_id: str | None = None, credential_id: str | None = None,
        messages: Sequence[MessageContent] | None = None, agent_id: str | None = None,
        origin: str = "user", backend: str | None = None,
        *, typed_transcript: bool = False,
    ) -> SessionDetail:
        return await self._run_agent_operation(
            agent_id, lambda: self._import_session(
                name, working_dir, claude_session_id, credential_id, messages,
                agent_id, origin, backend, typed_transcript=typed_transcript,
            ),
        )

    async def _import_session(
        self,
        name: str,
        working_dir: str | None = None,
        claude_session_id: str | None = None,
        credential_id: str | None = None,
        messages: Sequence[MessageContent] | None = None,
        agent_id: str | None = None,
        origin: str = "user",
        backend: str | None = None,
        *, typed_transcript: bool = False,
    ) -> SessionDetail:
        db = self.input_database()
        sid = uuid.uuid4().hex[:12]
        if typed_transcript and backend is None:
            raise ValueError("A typed transcript requires its original backend")
        typed_backend = backend if typed_transcript else None
        history = [
            message.model_copy(update={
                "seq": message.seq if typed_transcript else seq,
                "terminal_request_id": message.terminal_request_id if typed_transcript else None,
                "created_at": message.created_at or datetime.now(UTC).isoformat(),
                "tool_input": _imported_tool_input(message, typed_backend=typed_backend),
                "content": bound_activity_content(
                    message.type, transcript_result_content(message.type, message.content),
                    message.tool_input if typed_transcript else None, message.terminal_request_id,
                    message.runtime_metadata.model_dump() if message.runtime_metadata else None,
                ),
            })
            for seq, message in enumerate(messages or [])
        ]
        message_count = len(history)
        # SQLite accepts JSON that the HTTP response serializer can refuse.
        _IMPORT_MESSAGES_JSON.dump_json(history)
        rows = prepare_imported_message_rows(sid, history, typed_backend=typed_backend)
        next_seq = (history[-1].seq or 0) + 1 if history else 0
        response_history = [history_message(message.model_dump(exclude={"terminal_request_id"})) for message in history]

        async with db.configuration_lock:
            session = await self._create_session(
                agent_id, name, working_dir, credential_id, origin, backend,
                persist=False, session_id=sid,
            )
            get_harness(session.backend).validate_resume_id(claude_session_id)
            session.claude_session_id = claude_session_id
            detail = SessionDetail(
                **session_info(session, message_count).model_dump(),
                dispatch_state=DispatchState(**self._session_dispatch_snapshot(session)),
                next_message_seq=next_seq,
            )
            detail.model_dump_json()
            await db.install_session_history(
                dict(
                    id=session.id,
                    name=session.name,
                    working_dir=session.working_dir,
                    created_at=session.created_at,
                    claude_session_id=session.claude_session_id,
                    credential_id=session.credential_id,
                    agent_id=session.agent_id,
                    origin=session.origin,
                    backend=session.backend,
                    user_id=session.user_id,
                    defaults_source=session.defaults_source,
                    model=session.model,
                    reasoning_effort=session.reasoning_effort,
                    service_tier=session.service_tier,
                ),
                rows,
            )
            session.restore_message_state(count=message_count, next_seq=next_seq, duplicates=0)
            self.sessions[sid] = session

        detail.messages = response_history
        return detail

    async def archive_session(
        self, session_id: str, *, replace: bool = True, only_request_id: str | None = None,
        authorize: Callable[[], Awaitable[Callable[[], None]]] | None = None,
    ) -> Session | None:
        """Hide the current session and return a fresh one with the same
        user-visible settings (name / working_dir / credential_id).

        `replace=False` is the sidebar's archive button (sidebar-pins.md §6):
        the session is put away and nothing takes its place, so this returns
        None. A schedule that was set up from it then fires into throwaway
        sessions — there is no successor thread for it to follow.

        The old session row stays in the DB (with `archived = 1`) so the
        message history isn't lost — it just disappears from the default
        sessions list. The new session starts with no `claude_session_id`
        so the CLI begins a clean conversation, under the same agent.

        Agent-owned schedules follow the successor when their origin is rebound.

        If the old session has a running turn, it's interrupted first.
        An automatic owner may supply only_request_id: under the admission
        lock, any later request leaves the session open and is never stopped.
        """
        old = self.sessions.get(session_id)
        if old is None:
            raise ValueError(f"Session {session_id} not found")

        if self.db and await self.db.blocked_writer(session_id):
            raise ForkError(EXIT_MESSAGE, reason="writer_exit_unconfirmed", status_code=409)
        task = asyncio.create_task(self._archive_live_session(old, replace=replace, only_request_id=only_request_id,
                                                              authorize=authorize),
                                   name=f"archive-session-{session_id}")
        self._own_task(task)
        return await asyncio.shield(task)

    async def _retire_archive_resources(self, session: Session) -> None:
        """Join the reserved writer and its independent App work before removal."""
        await self.await_session_execution(session.id, timeout=_BACKEND_RETIRE_TIMEOUT)
        await self._join_session_owner_commands(session)
        await self._retire_application_history(session)

    async def _settle_session_schedule_fires(
        self, session_id: str, retired_session: Session | None, *, user_id: str | None,
    ) -> None:
        if self.db is None:
            return
        for row in await self.db.active_schedules_for_session(session_id):
            fire = ScheduleFire.from_active(row)
            assert fire is not None
            if await settle_original_fire(self, fire, session_id, retired_session=retired_session):
                # Own the notice before another handoff can wait or fail. A
                # subscriber may itself wait for the session lifecycle.
                self._own_task(asyncio.create_task(
                    self._broadcast({"type": "schedules_changed"}, user_id=user_id),
                    name=f"schedule-handoff-notice-{fire.fire_id}",
                ))

    async def _archive_live_session(
        self, old: Session, *, replace: bool, only_request_id: str | None = None,
        authorize: Callable[[], Awaitable[Callable[[], None]]] | None = None,
    ) -> Session | None:
        operation = (
            self.agent_operation(old.agent_id) if replace
            else self._retirement_operation(old.agent_id, only_request_id=only_request_id)
        )
        async with operation:
            archived, successor = await self._archive_original(old, replace=replace, only_request_id=only_request_id,
                                                               authorize=authorize)
            if not archived and only_request_id is None:
                raise ValueError(f"Session {old.id} not found")
            return successor

    async def _archive_original(
        self, session: Session, *, replace: bool = False, successor: Session | None = None,
        only_request_id: str | None = None, automatic: bool = False,
        authorize: Callable[[], Awaitable[Callable[[], None]]] | None = None,
        release_notice: asyncio.Future[None] | None = None,
        settle_relationship: Callable[[], None] | None = None,
    ) -> tuple[bool, Session | None]:
        # A competing explicit archive cannot wait on the operation whose gate
        # its caller may own. The lock covers the window before the Owner has
        # processed the first archive's reservation command.
        lifecycle_lock = self._session_lifecycle_lock(session.id)
        if self.sessions.get(session.id) is session and (
            lifecycle_lock.locked() or session._archive_reservation is not None
        ):
            if automatic:
                return False, None
            raise ValueError(f"Session {session.id} is already being archived")
        relationship = (self._session_relationship(session.id).changing() if settle_relationship is None
                        else nullcontext(settle_relationship))
        with relationship as settle:
            async with lifecycle_lock:
                if self.sessions.get(session.id) is not session:
                    return False, None
                if self.session_deleting(session.id):
                    if automatic:
                        return False, None
                    raise ValueError(f"Session {session.id} is being deleted")
                archived = await self._archive_reserved_session(
                    session, only_request_id=only_request_id, automatic=automatic, authorize=authorize,
                )
            if archived is None:
                return False, None
            snapshot, updated_app = archived
            replacing = replace or successor is not None
            new, failure = await self._prepare_archive_successor(session, successor) if replacing else (None, None)
            settle()

        # Subscribers can restore the same session or wait for a fire that
        # uses the settled relationship.
        event: dict[str, Any] = {
            "type": "session_archived",
            "old_session_id": session.id,
            "new_session_id": new.id if new else None,
            "name": new.name if new else session.name,
            "dispatch_state": snapshot,
        }
        if replacing:
            event.update(model=new.model if new else None,
                         reasoning_effort=new.reasoning_effort if new else None,
                         service_tier=new.service_tier if new else None)
        if failure is not None:
            event["archive_result"] = failure.result.model_dump()
        try:
            await self._publish_lifecycle(event, user_id=session.user_id, wrap_required_cancellation=automatic,
                                          release_notice=release_notice)
        finally:
            if updated_app is not None and self._application_manager is not None:
                await self._application_manager.broadcast_application("application_updated", updated_app)
        if failure is not None:
            raise failure
        return True, new

    async def _archive_reserved_session(
        self, session: Session, *,
        only_request_id: str | None = None, automatic: bool = False,
        authorize: Callable[[], Awaitable[Callable[[], None]]] | None = None,
    ) -> tuple[dict[str, Any], dict[str, Any] | None] | None:
        """Own one reservation, resource deadline, archive effect and release.

        Explicit close may interrupt; autoarchive instead keeps its original
        idle/revision decision and rolls back a refused database projection.
        """
        owner = self._session_owners.get(id(session)) or self._session_owner(session)
        decision = None
        archive = None
        reservation = object()
        if automatic:
            if owner.failed:
                return None
            operation = asyncio.current_task()
            assert operation is not None
            archive = AutoArchive(operation)
            decision = await owner.call_runtime(archive)
            if decision is None:
                return None
            reservation = decision.reservation
        try:
            if not automatic:
                check = await authorize() if authorize is not None else None
                refusal = None

                def may_close():
                    # Report the caller's refusal outside the session Owner.
                    nonlocal refusal
                    try:
                        check()
                    except Exception as error:
                        refusal = error
                        return False
                    return True

                command = CloseExecution("archived", reservation, only_request_id,
                                         may_close=may_close if check is not None else None)
                accepted = await self._close_original_execution(owner, command)
                if refusal is not None:
                    raise refusal
                if not accepted:
                    return None
            await self._retire_archive_resources(session)
            if automatic and owner.failed:
                return None
            await self._settle_session_schedule_fires(session.id, session, user_id=session.user_id)
            updated_app = None
            if self.db:
                write_check = await authorize() if authorize is not None else None
                if owner.failed and session.origin == "application" and session.app_id and owner.ended_input_ids:
                    if self._application_manager is not None and session.user_id is not None:
                        updated_app = await self._application_manager.archive_retired_builder(
                            session.id, session.app_id, session.user_id, owner.ended_input_ids, self._dispatch_generation,
                            archive_check=write_check,
                        )
                    else:
                        await self.db.archive_retired_builder(
                            session.id, session.app_id, owner.ended_input_ids, self._dispatch_generation,
                            archive_check=write_check,
                        )
                elif archive is not None:
                    try:
                        await self.db.update_session_field(session.id, archived=True, before_update=archive.before_update)
                    except Exception as error:
                        # Only a refusal of this write, before SQL dispatch.
                        # Release failures and lost acknowledgements stay distinct.
                        if not archive.write_started:
                            archive.refusal = error
                        raise
                elif write_check is not None:
                    await self.db.update_session_field(session.id, archived=True, before_update=write_check,
                                                       verify_configuration=ConfigurationGuard(write_check))
                else:
                    await self.db.update_session_field(session.id, archived=True)
            if decision is not None:
                try:
                    removed = await owner.call_runtime(decision)
                except SessionOwnerUnavailable:
                    if not owner.failed:
                        raise
                    removed = False
                if not removed:
                    if self.db:
                        await self.db.update_session_field(session.id, archived=False)
                    return None
            else:
                self.sessions.pop(session.id, None)
                self._session_removed(session)
            snapshot = self._archive_dispatch(session)
            if archive is not None:
                archive.projected = True
            return snapshot, updated_app
        finally:
            if self.sessions.get(session.id) is session and self._session_owners.get(id(session)) is owner:
                await self._release_session_reservation(owner, ReleaseArchive(reservation))

    def _archive_dispatch(self, session: Session) -> dict[str, Any]:
        snapshot = self._session_dispatch_snapshot(session)
        session._dispatch_revision += 1
        snapshot["revision"] = session._dispatch_revision
        self._archived_dispatch[session.id] = (session._dispatch_paused, snapshot["revision"], session._dispatch_order)
        return snapshot

    async def _prepare_archive_successor(
        self, old: Session, new: Session | None,
    ) -> tuple[Session | None, SessionArchiveFailed | None]:
        """Finish the durable relationship before subscribers see the archive."""
        # New session inherits agent / name / working_dir / credential_id /
        # origin but starts with no claude_session_id (fresh conversation).
        stage: SessionArchiveFailureStage = "successor_creation"
        try:
            if new is None:
                # Credential deletion propagates through the live registry.
                # Keep private creation, initialization and registration inside
                # its existing configuration boundary so it cannot miss us.
                db = self.input_database()
                async with db.configuration_lock:
                    credential_id = await db.get_archived_credential_id(old.id, old.user_id)
                    # Deleting a delegation's parent can detach the stored
                    # writer while its live object still has no App ID.
                    app_id = old.app_id
                    if old.origin == "delegation" and app_id is None:
                        app_id = await db.writer_app_id(old.id)
                    new = await self._create_session(
                        agent_id=old.agent_id, name=old.name or None, working_dir=old.working_dir,
                        credential_id=credential_id, origin=old.origin, backend=old.backend, app_id=app_id,
                        archive_source=old.id,
                        defaults_source=old.defaults_source, model=old.model,
                        reasoning_effort=old.reasoning_effort, service_tier=old.service_tier,
                    )

            # Rebinding changes only the origin; keep the schedule's cadence
            # and the registered Runner's ownership unchanged.
            stage = "schedule_rebinding"
            if self.db:
                await self.db.repoint_schedules_origin(old.id, new.id)
        except Exception as error:
            message = str(error)
            if stage == "successor_creation" and isinstance(error, WorkspaceError):
                message += (
                    " Ask an administrator to verify ownership and grant access to this exact directory."
                    " After access is granted, restore the archived session and run /archive again."
                    " You can also start a new session in an allowed directory."
                )
            failure = SessionArchiveFailed(SessionArchiveResult(
                old_session_id=old.id, new_session_id=new.id if new is not None else None,
                failure_stage=stage, message=message,
            ))
            failure.__cause__ = error
            return new, failure
        return new, None

    async def auto_archive_scheduled_session(
        self, session_id: str, *, expected_session: Session | None = None, release_notice: asyncio.Future[None] | None = None,
    ) -> bool:
        """Apply the schedule or abandoned-delegation-setup archive policy.

        Unlike `archive_session`, no replacement thread is created — the
        next fire or fresh delegation creates its own session. Delegation
        setup cleanup calls this only before admission; completing an admitted
        round never requests archival. No-op if the session is gone,
        not auto-archivable by origin, or still running. Returns True
        if it archived.
        """
        session = self.sessions.get(session_id)
        if (
            session is None
            or expected_session is not None and session is not expected_session
            or session.origin not in self._AUTO_ARCHIVE_ELIGIBLE
        ):
            return False
        task = asyncio.create_task(self._archive_original(session, automatic=True, release_notice=release_notice),
                                   name=f"auto-archive-{session.id}")
        self._own_task(task)
        archived, _ = await asyncio.shield(task)
        return archived

    async def evict_agent_sessions(self, agent_id: str) -> list[str]:
        """Drop all live sessions owned by an agent from the in-memory map
        (used before the agent's archive is persisted). Stops any running turn
        and confirms result recording before removing its live sessions.
        Returns the evicted session ids.
        """
        task = asyncio.create_task(self._evict_agent_sessions(agent_id),
                                   name=f"evict-agent-sessions-{agent_id}")
        self._own_task(task)
        return await asyncio.shield(task)

    async def _evict_agent_sessions(self, agent_id: str) -> list[str]:
        sessions = [session for session in self.sessions.values() if session.agent_id == agent_id]
        reservations: dict[str, tuple[SessionOwner, _AgentArchiveReservation]] = {}

        async def check(session: Session, *, locked: bool) -> _AgentArchiveReservation | None:
            refusal = AgentLifecycleConflict if reservations else _ArchivePreflightRefused
            try:
                if self.db and await self.db.blocked_writer(session.id):
                    raise refusal(EXIT_MESSAGE)
            except DatabaseBusy as error:
                raise refusal("Session writer check is busy; retry Agent archive") from error
            existing = session._archive_reservation
            original = self._session_owners.get(id(session))
            if existing is not None and not (
                isinstance(existing, _AgentArchiveReservation) and existing.agent_id == agent_id
                and agent_id in self._closed_agents and original is not None and original.session is session
            ):
                raise refusal(f"Session {session.id} is already being archived")
            if (self.sessions.get(session.id) is not session or session.agent_id != agent_id
                    or not locked and self._session_lifecycle_lock(session.id).locked()
                    or self.session_deleting(session.id) or session._forking
                    or existing is None and session._admission_closed and not (original and original.failed)):
                raise refusal(f"Session {session.id} is changing; retry Agent archive")
            return existing

        # Reject a known conflict anywhere before interrupting the first turn.
        for session in sessions:
            await check(session, locked=False)
        try:
            for session in sessions:
                lock = self._session_lifecycle_lock(session.id)
                if lock.locked():
                    refusal = AgentLifecycleConflict if reservations else _ArchivePreflightRefused
                    raise refusal(f"Session {session.id} is changing; retry Agent archive")
                async with lock:
                    existing = await check(session, locked=True)
                    owner = self._session_owners.get(id(session)) or self._session_owner(session)
                    reservation = existing or _AgentArchiveReservation(agent_id)
                    reservations[session.id] = owner, reservation
                    if not reservation.closed:
                        if not await self._close_original_execution(owner, CloseExecution("archived", reservation)):
                            raise SessionOwnerUnavailable("Original session did not confirm archive retirement")
                        reservation.closed = True
                    await self._retire_archive_resources(session)
                    await self._settle_session_schedule_fires(session.id, session, user_id=session.user_id)
            # A storage failure in any captured request keeps every session
            # available for verification, instead of partially evicting them.
            evicted = []
            for session in sessions:
                if self.sessions.get(session.id) is not session:
                    continue
                self.sessions.pop(session.id, None)
                self._session_removed(session)
                snapshot = self._archive_dispatch(session)
                evicted.append(session.id)
                await self._broadcast(
                    {"type": "session_archived", "old_session_id": session.id,
                     "new_session_id": None, "name": session.name, "dispatch_state": snapshot},
                    user_id=session.user_id,
                )
            return evicted
        finally:
            for sid, (owner, reservation) in reservations.items():
                if reservation.closed and agent_id in self._closed_agents:
                    continue
                if self.sessions.get(sid) is owner.session and self._session_owners.get(id(owner.session)) is owner:
                    await self._release_session_reservation(owner, ReleaseArchive(reservation))

    async def list_live_session_infos(
        self, user_id: str | None = None, *, agent_id: str | None = None,
    ) -> list[SessionInfo]:
        input_sessions = await self.input_database().sessions_with_inputs(user_id)
        return [session_info(session, has_inputs=session.id in input_sessions)
                for session in self.list_sessions(user_id) if agent_id is None or session.agent_id == agent_id]

    async def list_archived_sessions(
        self, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return SessionInfo-shaped dicts for every archived DB row.

        Pulled lazily from the DB (archived sessions aren't kept in the
        in-memory `self.sessions` map), so the owner filter is the database's
        job here rather than `list_sessions`'. Caller turns them into Pydantic
        models for the response.
        """
        rows = await self.input_database().load_archived_sessions(
            user_id=user_id, unavailable_rewinds=tuple(self._unavailable_rewind_archives),
        )
        out: list[dict[str, Any]] = []
        for row in rows:
            out.append(session_info(row, row["message_count"], archived=True,
                                    transcript_integrity="duplicate_seq" if row["duplicate_seqs"] else "ok").model_dump())
        return out

    async def load_archived_session_info(
        self, session_id: str, user_id: str | None = None,
    ) -> SessionInfo | None:
        rows = await self._load_archived_history(session_id, user_id)
        if not rows:
            return None
        row = rows[0]
        return session_info(row, row["message_count"], archived=True,
                            transcript_integrity="duplicate_seq" if row["duplicate_seqs"] else "ok")

    async def load_archived_session_detail(
        self, session_id: str, user_id: str | None = None, *, tool_context: SavedToolContext | None = None,
        acp_invocations: set[int] | None = None, include_terminal_identity: bool = False,
    ) -> SessionDetail | None:
        """Read full message history for an archived session straight
        from the DB. Returns None if the id isn't an archived row — or isn't
        one of `user_id`'s, which a caller must not be able to tell apart.
        """
        database = self.input_database()
        rows = await self._load_archived_history(session_id, user_id)
        match = rows[0] if rows else None
        if match is None:
            return None
        # Windowed like a live open, and counted separately: `len(messages)`
        # stopped being the message count once a window is all we fetch
        # (polish-2026-09.md §4 B2).
        messages_raw = await database.load_messages(
            session_id, limit=_ARCHIVED_MESSAGE_WINDOW, newest_first=True, tool_context=tool_context,
            acp_invocations=acp_invocations, include_terminal_identity=include_terminal_identity,
        )
        messages = [history_message(row) for row in messages_raw]
        total, duplicates = match["message_count"], match["duplicate_seqs"]
        if duplicates:
            messages = []
        oldest = messages[0].seq if messages else None
        return SessionDetail(
            **session_info(match, total, archived=True, transcript_integrity="duplicate_seq" if duplicates else "ok").model_dump(),
            context_state=_session_from_row(match).context_state,
            context_generation=self._dispatch_generation,
            messages=messages,
            pending_questions=[],
            oldest_loaded_seq=oldest,
            has_more_messages=await database.has_messages_before(session_id, oldest),
            next_message_seq=max((m.seq for m in messages if m.seq is not None), default=-1) + 1,
        )

    async def _load_archived_history(self, session_id: str, user_id: str | None) -> list[dict[str, Any]]:
        return await self.input_database().load_archived_sessions(
            user_id=user_id, session_id=session_id,
            unavailable_rewinds=(session_id,) if session_id in self._unavailable_rewind_archives else (),
        )

    async def join_browser_restorations(self) -> None:
        # Initialization joins originals before replacing locks, owners or DB.
        tasks = [record.task for record in self._browser_restorations.values() if record.task is not None]
        if tasks:
            await asyncio.gather(*(asyncio.shield(task) for task in tasks), return_exceptions=True)

    async def _browser_restore_target(
        self, session_id: str, user_id: str | None, request: SessionRestoreRequest | None,
    ) -> RestoreOperation | dict[str, Any]:
        """Prefer original proof, even if the target disappeared during the binding read."""
        def account_full() -> bool:
            return self._restore_counts[user_id] >= _RESTORES_PER_ACCOUNT

        def original() -> RestoreOperation | None:
            if request is None or request.service_generation != self._dispatch_generation:
                return None
            record = self._browser_restorations.get(request.operation_id)
            # Another account can register this ID after our account filled.
            # Its record cannot supersede our refusal. Still verify our target.
            if record is not None and record.actor != user_id and account_full():
                return None
            if record is not None and (record.actor, record.session_id) != (user_id, session_id):
                raise RestoreRefused("Restore identity not found", 404)
            return record

        if (record := original()) is not None:
            return record
        binding = await self.db.get_session_binding(session_id) if self.db else None
        if (record := original()) is not None:
            return record
        if binding is None or user_id is not None and binding["user_id"] != user_id:
            raise RestoreRefused("Session not found", 404)
        # Both limits are monotone for this generation. An unregistered
        # identity cannot run later, even if its refusal was lost.
        if (request is not None and request.service_generation == self._dispatch_generation
                and (account_full() or len(self._browser_restorations) >= _RESTORES_PER_GENERATION)):
            return RestoreOperation(user_id, session_id, request.service_generation, "sealed", status_code=429,
                                    message="Restoration limit reached. A service restart is required to restore more sessions.")
        return binding

    def _register_browser_restore(self, operation_id: str, record: RestoreOperation) -> None:
        self._browser_restorations[operation_id] = record
        self._restore_counts[record.actor] += 1

    def _browser_restore_status(self, operation_id: str | None, record: RestoreOperation | None,
                                state: str = "not_registered") -> SessionRestoreStatus:
        return SessionRestoreStatus.model_validate({
            "service_generation": record.generation if record else self._dispatch_generation, "operation_id": operation_id,
            "state": record.state if record else state,
            "status_code": record.status_code if record else None, "message": record.message if record else None,
        })

    async def browser_restore_status(self, session_id: str, user_id: str | None,
                                     request: SessionRestoreRequest | None = None, *, seal: bool = False) -> SessionRestoreStatus:
        target = await self._browser_restore_target(session_id, user_id, request)
        if request is None:
            operation_id = self._active_browser_restorations.get((user_id, session_id))
            record = self._browser_restorations.get(operation_id) if operation_id else None
            return self._browser_restore_status(operation_id, record, "idle")
        if request.service_generation != self._dispatch_generation:
            return self._browser_restore_status(request.operation_id, None,
                "generation_retired" if self._restore_previous_writers_retired else "generation_unknown")
        # Registration and sealing linearize here, after the last storage await.
        record = target if isinstance(target, RestoreOperation) else None
        if record is None and seal:
            record = RestoreOperation(user_id, session_id, request.service_generation, "sealed")
            self._register_browser_restore(request.operation_id, record)
        return self._browser_restore_status(request.operation_id, record)

    async def browser_restore(self, session_id: str, user_id: str | None,
                               request: SessionRestoreRequest) -> SessionRestoreStatus:
        same_generation_at_entry = request.service_generation == self._dispatch_generation
        target = await self._browser_restore_target(session_id, user_id, request)
        if not same_generation_at_entry:
            raise RestoreRefused("Restore service generation changed; confirm the original identity", 409)
        if isinstance(target, RestoreOperation):
            record = target
        else:
            # Only new registrations require open admission. No await before task ownership.
            if (self._input_state != "ready" or self._admission_closed
                    or request.service_generation != self._dispatch_generation):
                raise RestoreRefused("Browser restoration admission is closed", 503)
            agent_id = target["agent_id"]
            record = RestoreOperation(user_id, session_id, request.service_generation, "running")
            self._register_browser_restore(request.operation_id, record)
            if (user_id, session_id) in self._active_browser_restorations:
                record.state, record.status_code, record.message = "finished", 409, "Another restoration is still running"
            else:
                self._active_browser_restorations[user_id, session_id] = request.operation_id

                async def run() -> tuple[int, str] | None:
                    try:
                        async with self.agent_operation(agent_id, creates_session=False):
                            await self._unarchive_session(session_id, user_id)
                        return None
                    except ValueError as error:
                        return 404, str(error)
                    except ForkError as error:
                        return error.status_code, str(error)
                    except Exception:
                        return 500, "Restoration could not finish. Confirm the current session state."

                task = asyncio.create_task(run(), name=f"browser-restore-{session_id}")
                record.task = task
                original = record

                def ended(done: asyncio.Task[tuple[int, str] | None]) -> None:
                    result = (500, "Restoration ended without a confirmed result") if done.cancelled() else done.result()
                    original.state, original.task = "finished", None
                    if result is not None:
                        original.status_code, original.message = result
                    if self._active_browser_restorations.get((user_id, session_id)) == request.operation_id:
                        self._active_browser_restorations.pop((user_id, session_id))

                task.add_done_callback(ended)
                self._own_task(task)
        if record.task is not None:
            await asyncio.shield(record.task)
        return self._browser_restore_status(request.operation_id, record)

    async def unarchive_session(
        self, session_id: str, user_id: str | None = None, *, release_notice: asyncio.Future[None] | None = None,
    ) -> Session:
        binding = await self.db.get_session_binding(session_id) if self.db else None
        if binding is None or (user_id is not None and binding["user_id"] != user_id):
            raise ValueError(f"Archived session {session_id} not found")
        return await self._run_agent_operation(
            binding["agent_id"], lambda: self._unarchive_session(session_id, user_id, release_notice=release_notice),
            creates_session=False,
        )

    async def _publish_lifecycle(
        self, event: dict[str, Any], *, user_id: str | None, returning: bool = False,
        release_notice: asyncio.Future[None] | None = None, wrap_required_cancellation: bool = False,
    ) -> None:
        """Publish the committed change to its captured audience. An independent return ends at handoff."""
        notice = self._broadcast(event, user_id=user_id, wrap_required_cancellation=wrap_required_cancellation)
        if not returning and release_notice is None:
            await notice
            return
        task = asyncio.create_task(notice, name=f"lifecycle-{event['type']}")
        self._own_task(task)
        if release_notice is not None and not release_notice.done():
            await asyncio.wait((task, release_notice), return_when=asyncio.FIRST_COMPLETED)
            if not release_notice.done():
                task.result()

    async def _unarchive_session(
        self, session_id: str, user_id: str | None = None, *, returning: OwnedTaskContext | None = None,
        wait_for_lifecycle: bool = True, release_notice: asyncio.Future[None] | None = None,
    ) -> Session:
        lock = self._session_lifecycle_lock(session_id)
        if not wait_for_lifecycle and lock.locked():
            raise SessionAdmissionBusy("Original session lifecycle is busy")
        async with lock:
            if self.session_deleting(session_id):
                raise SessionAdmissionClosed("Session is being deleted")
            if returning is not None:
                self._require_task_return(returning, session_id, user_id)
            current = self.sessions.get(session_id)
            if returning is not None and current is not None:
                if current._archive_reservation is not None or current._forking:
                    raise SessionAdmissionBusy("Original session is busy (forking or archiving)")
                if current.user_id != user_id or current._admission_closed or self.session_owner_failed(session_id):
                    raise SessionAdmissionClosed("Original session admission is unavailable")
                return current
            session, has_inputs = await self._restore_archived_session(session_id, user_id, returning=returning)
        await self._publish_lifecycle({
            "type": "session_unarchived", "session_id": session.id, "name": session.name,
            "session": session_info(session, has_inputs=has_inputs).model_dump(mode="json"),
            "dispatch_state": self._session_dispatch_snapshot(session),
        }, user_id=session.user_id, returning=returning is not None, release_notice=release_notice)
        return session

    async def _restore_archived_session(
        self, session_id: str, user_id: str | None = None, *, returning: OwnedTaskContext | None = None,
    ) -> tuple[Session, bool]:
        """Restore the live session and keep the archived row's input-presence fact.

        Refuses unknown / non-archived ids with ValueError — and an id that
        belongs to another account is one of those, indistinguishably, which is
        what keeps a 404 from confirming it exists.
        """
        if self.db is None:
            raise ValueError("DB not initialized")
        await self.db.require_application_session_writable(session_id)
        rows = await self._load_archived_history(session_id, user_id)
        match = rows[0] if rows else None
        if match is None:
            raise SessionAdmissionClosed(f"Archived session {session_id} not found")
        await self.db.verify_ticket_acceptance_limits(session_id)
        message_state = match["message_count"], match["next_message_seq"], match["duplicate_seqs"]
        if returning is not None:
            await self.require_active_agent(match["agent_id"])
            binding = returning.return_binding
            if not await self.db.request_in_model_history(session_id, binding.reference.request_id, binding.captured_after_seq):
                raise SessionAdmissionClosed("The calling ticket has handed off its model context")
            origin = binding.context.origin
            if origin.session_id == session_id:
                batch = await self.db.ticket_batch_state(session_id, origin.request_id)
                if batch is not None and (batch not in TICKET_BATCH_RETURN_STATES
                        or await self.db.handoff_human_executions(session_id, origin.request_id) is None):
                    raise SessionAdmissionClosed("The calling ticket batch is paused or its human authorization has changed")
            # Recheck the process-local owner after the storage reads as well.
            self._require_task_return(returning, session_id, user_id)
        def require_directory() -> None:
            require_rewind_worktree(match["working_dir"], match["rewind_binding"])

        db = self.db
        marker = None
        original_metadata = match["fork_metadata"]
        if match["rewind_binding"] is not None:
            marker = uuid.uuid4().hex

        async def install() -> Session:
            expected_archived = match["archived"] if marker is None else False
            target = None
            settled = None

            async def register() -> Session:
                async with db.configuration_lock:
                    current = await db.load_session_for_restore(session_id, user_id, target, settled)
                    if current is None or current["archived"] != expected_archived:
                        raise SessionAdmissionClosed("The original archive restore was superseded")
                    session = _session_from_row(current)
                    if marker is None:
                        await db.update_session_field(session_id, archived=False)
                    else:
                        require_rewind_worktree(session.working_dir, session.rewind_binding)
                    paused, revision, order = self._archived_dispatch.pop(session_id, (False, 0, 0))
                    session._dispatch_paused = paused
                    session._dispatch_revision, session._dispatch_order = revision + 1, order
                    session.restore_message_state(*message_state)
                    self.sessions[session.id] = session
                    self._unavailable_rewind_archives.discard(session.id)
                    self.reopen_application_session_work(session.id)
                    return session

            try:
                if marker is None:
                    session = await register()
                else:
                    target = await db.begin_bound_archive_restore(
                        session_id, original_metadata, marker, target=RestoreTarget.from_row(match), was_archived=match["archived"],
                        require_current_directory=require_directory,
                    )
                    if target is None:
                        raise SessionAdmissionClosed("The original archive restore was superseded")
                    settled = await self._settle_rewind_restore(db, session_id, target, marker)
                    session = await self._register_settled_rewind(db, session_id, settled, target, register)
            except (WorktreeChanged, ApplicationDeleting) as error:
                raise SessionAdmissionClosed(str(error)) from error
            from .owner_runtime import ReadContext

            await self._session_owner(session).call_runtime(ReadContext())
            return session

        session = await complete_cleanup(install())
        return session, match["has_inputs"]

    def _require_task_return(self, owned: OwnedTaskContext, session_id: str, user_id: str | None) -> None:
        if (self._admission_closed or self.session_deleting(session_id) or self.session_owner_failed(session_id)
                or receive_return(owned, session_id=session_id, user_id=user_id,
                                  work_id=owned.return_binding.work_id) is None):
            raise SessionAdmissionClosed("Original task return admission is unavailable")

    async def _task_return_eligibility(
        self, owned: OwnedTaskContext | None, *, session_id: str, work_id: str | None,
        on_agent_bound: Callable[[str | None], None] | None = None,
    ) -> tuple[str | None, KnowledgeContext] | ReturnRefused:
        """Check without restoring membership or reserving execution resources."""
        if owned is None:
            return ReturnRefused("binding_unavailable")
        binding = owned.return_binding
        reference = binding.reference
        if reference.session_id != session_id or binding.work_id != work_id:
            return ReturnRefused("binding_unavailable")
        context = receive_return(owned, session_id=session_id, user_id=reference.user_id, work_id=work_id)
        if self._admission_closed or self.session_deleting(session_id) or context is None:
            return ReturnRefused("admission_closed")
        if self.session_owner_failed(session_id):
            return ReturnRefused("destination_unavailable", SessionOwnerUnavailable("Destination owner is unavailable"))
        # Observe the Agent seal as soon as the original account is verified.
        # Even the next binding or ticket read can be busy on every retry.
        live = self.sessions.get(session_id)
        if live is not None and live.user_id == reference.user_id and on_agent_bound is not None:
            on_agent_bound(live.agent_id)
        row = await self.input_database().get_session_binding(session_id)
        if row is None or row["user_id"] != reference.user_id:
            return ReturnRefused("destination_unavailable")
        if on_agent_bound is not None:
            on_agent_bound(row["agent_id"])
        if context.origin.session_id == session_id:
            if await self.input_database().ticket_input_has_joined_batch(session_id, context.origin.request_id):
                return ReturnRefused("admission_closed", SessionAdmissionClosed("The original input joined a ticket batch"))
            # Revocation must be visible even if the lifecycle permit remains
            # busy and the return cannot reach the Owner's final batch check.
            batch = await self.input_database().ticket_batch_state(session_id, context.origin.request_id)
            if batch is not None and batch not in TICKET_BATCH_RETURN_STATES:
                return ReturnRefused("admission_closed", SessionAdmissionClosed("The calling ticket batch is paused"))
        if not await self.input_database().request_in_model_history(session_id, reference.request_id, binding.captured_after_seq):
            return ReturnRefused("admission_closed", SessionAdmissionClosed("The calling ticket has handed off its model context"))
        await self.require_active_agent(row["agent_id"])
        return row["agent_id"], context

    async def _restore_task_return(
        self, owned: OwnedTaskContext | None, *, session_id: str, work_id: str | None,
        wait_for_lifecycle: bool = True,
    ) -> tuple[Session, KnowledgeContext] | None:
        """Restore only the fixed, still-authorized caller of independent work."""
        if owned is None:
            return None
        binding = owned.return_binding
        reference = binding.reference
        try:
            eligibility = await self._task_return_eligibility(owned, session_id=session_id, work_id=work_id)
            if isinstance(eligibility, ReturnRefused):
                return None
            agent_id, _ = eligibility
            session = await self._run_agent_operation(
                agent_id, lambda: self._unarchive_session(
                    reference.session_id, reference.user_id, returning=owned, wait_for_lifecycle=wait_for_lifecycle,
                ),
                creates_session=False, wait_for_lifecycle=wait_for_lifecycle,
            )
        except SessionAdmissionBusy:
            raise
        except (SessionAdmissionClosed, ApplicationDeleting):
            return None
        context = receive_return(owned, session_id=session.id, user_id=session.user_id, work_id=binding.work_id)
        return (session, context) if context is not None else None

    def _is_archived_history(self, session_id: str, binding: dict[str, Any]) -> bool:
        return bool(binding["archived"] or session_id in self._unavailable_rewind_archives)

    async def session_presence(self, session_id: str, user_id: str) -> SessionPresence:
        binding = await self.input_database().get_session_binding(session_id)
        # A post-commit hook can fail after the row disappears. Read the
        # registration after SQLite so absence cannot hide such an operation.
        deletion = self._archived_deletions.get(session_id)
        return SessionPresence(
            archived=self._is_archived_history(session_id, binding)
            if binding is not None and binding["user_id"] == user_id else None,
            deletion_pending=deletion is not None and deletion[0] == user_id,
        )

    async def _check_archived_writers(self, session_id: str) -> None:
        """No original Owner remains to attest to the archived subtree's exit."""
        from ..execution_identity import process_group_exited
        from ..fork_git import application_git_pending

        assert self.db is not None
        app_id = await self.db.writer_app_id(session_id)
        if app_id is None:
            return
        ids, inputs, tasks = await self.db.application_writer_facts(app_id, subtree=session_id)
        if tasks or await application_git_pending(self.db, app_id, ids) or any(
            input_key(*entry) not in self.db.retired_app_inputs and not process_group_exited(entry[4], entry[3])
            for entry in inputs
        ):
            raise ForkError(EXIT_MESSAGE, reason="writer_exit_unconfirmed", status_code=409)

    async def delete_session(
        self, session_id: str, *, only_empty_application: str | None = None, expected_session: Session | None = None,
        archived_user_id: str | None = None,
        only_empty_origin: Literal["application", "app"] = "application",
        _creation_cleanup: bool = False,
    ) -> bool:
        session = self.sessions.get(session_id)
        if only_empty_application is not None:
            if session is None or (expected_session is not None and session is not expected_session):
                return False
            conditional = asyncio.create_task(
                self._delete_empty_application_session(session, only_empty_origin, only_empty_application),
                name=f"delete-empty-session-{session_id}",
            )
            self._own_task(conditional)
            return await asyncio.shield(conditional)
        if archived_user_id is None and session is not None and (session._archive_reservation is not None or session._forking):
            raise self._session_deletion_busy()
        async with self._session_lifecycle_lock(session_id):
            session = self.sessions.get(session_id)
            if expected_session is not None and session is not expected_session:
                return False
            audience: str | None
            if session is not None:
                if archived_user_id is not None:
                    return False
                if session._forking or session._archive_reservation is not None:
                    raise self._session_deletion_busy()
                audience, task = session.user_id, session._deletion_task
            elif archived := self._archived_deletions.get(session_id):
                audience, task = archived
            else:
                binding = await self.db.get_session_binding(session_id) if self.db is not None else None
                if binding is None or not self._is_archived_history(session_id, binding):
                    return False
                audience, task = binding["user_id"], None
            if archived_user_id is not None and audience != archived_user_id:
                return False
            if task is None or task.done():
                if audience is None:
                    raise ValueError("The session has no attachment owner")
                with self._session_deletion_preflight(session_id):
                    if self.db is not None:
                        await self.db.check_session_deletion(session_id)
                        if await self.db.blocked_writer(session_id):
                            raise ForkError(EXIT_MESSAGE, reason="writer_exit_unconfirmed", status_code=409)
                        if session is None:
                            await self._check_archived_writers(session_id)
                    # The Owner can reserve a fork while the preflight awaits SQLite.
                    if self.sessions.get(session_id) is not session:
                        return False
                    if session is not None and (session._forking or session._archive_reservation is not None):
                        raise self._session_deletion_busy()
                    self._close_independent_session_work(session_id, permanent=True)
                    task = asyncio.create_task(
                        self._delete_captured_session(session_id, session, audience, creation_cleanup=_creation_cleanup),
                        name=f"delete-session-{session_id}",
                    )
                    if session is None:
                        self._archived_deletions[session_id] = (audience, task)
                    else:
                        session._deletion_task = task
                    self._own_task(task)
        return await asyncio.shield(task)

    @staticmethod
    def _session_deletion_busy() -> ForkError:
        return ForkError("A fork or archive is still using this session; retry deletion when it completes",
                         reason="session_lifecycle_busy", status_code=409)

    async def _delete_empty_application_session(self, session: Session, origin: str, app_id: str) -> bool:
        async with self._retirement_operation(session.agent_id):
            owner = self._session_owners.get(id(session)) or self._session_owner(session)
            if not await self._close_original_execution(owner, CloseExecution("deleted", only_empty_application=(origin, app_id))):
                return False
            # A successful proof can outlive the live registry entry. Its original
            # Session still holds the result of an overlapping explicit deletion.
            task = session._deletion_task
            if task is not None and (not task.done() or self.sessions.get(session.id) is not session):
                return await asyncio.shield(task)
            return await self.delete_session(session.id, expected_session=session, _creation_cleanup=True)

    async def _delete_captured_session(
        self, session_id: str, session: Session | None, audience: str, *, creation_cleanup: bool = False,
    ) -> bool:
        if session is None:
            return await self._finish_session_deletion(session_id, session, audience, creation_cleanup=creation_cleanup)
        async with self._retirement_operation(session.agent_id):
            owner = self._session_owners.get(id(session)) or self._session_owner(session)
            if not await self._close_original_execution(owner, CloseExecution("deleted")):
                raise SessionOwnerUnavailable("Original session did not confirm closure")
            await self.await_session_execution(session_id, timeout=_BACKEND_RETIRE_TIMEOUT)
            await self._join_session_owner_commands(session)
            if session.app_id is None and self.db is not None:
                session.app_id = await self.db.retain_application_session_owner(session_id)
            return await self._finish_session_deletion(session_id, session, audience, creation_cleanup=creation_cleanup)

    async def _finish_session_deletion(
        self, session_id: str, session: Session | None, audience: str, *, creation_cleanup: bool = False,
    ) -> bool:
        from ..applications import application_manager
        from ..bg_tasks import bg_task_manager
        from ..delegations import delegation_manager

        work: list[Awaitable[None]] = []
        if bg_task_manager._db is self.db:
            work.append(bg_task_manager.retire_session(session_id))
        if delegation_manager.db is self.db:
            work.append(delegation_manager.retire_session(session_id, permanent=True))
        results = await asyncio.gather(*work, return_exceptions=True)
        errors = [result for result in results if isinstance(result, BaseException)]
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("Original session work retirement failed", errors)
        await self._settle_session_schedule_fires(session_id, session, user_id=audience)
        # Materialize descendant ID references before removing the parent row:
        # the ancestor chain cannot resolve a deleted parent afterward.
        await self._blit_attachments_to_descendant_forks(session_id)
        linked_schedule_history = False
        unbound_apps: list[dict[str, Any]] = []
        app_mgr = self._application_manager if self._application_manager is not None else application_manager
        try:
            if self.db is not None:
                seal_factory = (
                    (lambda: delegation_manager.seal_session_deletion(session_id))
                    if delegation_manager.db is self.db else nullcontext
                )
                if app_mgr.db is self.db:
                    linked_schedule_history, unbound_apps = await app_mgr.delete_bound_session(
                        session_id, audience,
                        writers_retired=not creation_cleanup,
                        seal_factory=seal_factory,
                    )
                else:
                    async with seal_factory():
                        linked_schedule_history = await self.db.delete_session(session_id)
        except ScheduleFireDeletionPending as error:
            raise ForkError(str(error), reason="schedule_fire_reconciliation_pending", status_code=409) from error
        if session is not None and self.sessions.get(session_id) is session:
            self.sessions.pop(session_id)
            self._session_removed(session)
        self._archived_dispatch.pop(session_id, None)
        self._forget_deleted_owners(session_id)
        self._unavailable_rewind_archives.discard(session_id)
        self._archived_deletions.pop(session_id, None)
        await self._broadcast({"type": "session_deleted", "session_id": session_id}, user_id=audience)
        if linked_schedule_history:
            await self._broadcast({"type": "schedules_changed"}, user_id=audience)
        for app_row in unbound_apps:
            await app_mgr.broadcast_application("application_updated", app_row)
        # Native transcripts and already authorized downloads may still use
        # the original attachment/spill paths. Row deletion is not proof that
        # these references have ended, so it does not authorize file removal.
        return True
