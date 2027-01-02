"""Session forks, full working-directory copies, and startup recovery."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import fork_helpers
from ..aio import complete_cleanup
from ..application_resources import BuildDirectory, BuildRefused, data_dir_for
from ..attachments import AttachmentError
from ..attachments import get_path as get_attachment_path
from ..credential_bindings import CredentialBindingError
from ..db.applications import (
    ApplicationDeleting,
    require_application_writable,
    writer_application,
    writer_role,
)
from ..db.base import DatabaseBusy
from ..db.forks import RevertState, RewindBinding
from ..db.sessions import DuplicateMessageSequences, live_fork_metadata
from ..fork_git import (
    GitRetirementCancelled,
    GitRetirementPending,
    StashObservation,
    WorktreeChanged,
    git_scope,
    require_rewind_worktree,
    worktree_blocked,
    worktree_for,
    worktree_lock,
)
from ..harness import BackendForkNotSupported, HarnessRun, get_harness
from ..harness.assembly import McpMountConflict
from ..harness.fork import ForkCheckpoint, ForkCwd, ForkHooks, read_fork_checkpoint
from ..models import MessageContent
from ..workspace import WorkspaceError, confine
from .agy_history import verify_reserved_acp_history
from .base import (
    ActiveRun,
    ForkError,
    Session,
    SessionManagerBase,
    logger,
)
from .fork_directory import (
    CopyDestinationExists,
    CopyDirectory,
    CopyLocation,
    ForkDirectoryError,
    fd_path,
    fork_copy_root,
    remove_copy,
)
from .fork_git_layout import GitLayoutError, require_independent_git_layout
from .owner_runtime import (
    CheckRewindHistory,
    OwnForkProcess,
    ReserveFork,
    RetireProcess,
)
from .runtime_types import SessionOwnerUnavailable

if TYPE_CHECKING:
    from ..database import Database
    from ..fork_git import GitResult, Worktree
    from .owner import SessionOwner


def _duplicate_transcript_error() -> ForkError:
    return ForkError(
        "Transcript has duplicate sequences; export and review the original rows",
        reason="duplicate_message_sequences", status_code=409,
    )


def _require_app_directory(directory: BuildDirectory, working_dir: str) -> None:
    try:
        directory.require_current(working_dir)
    except BuildRefused as error:
        raise WorktreeChanged(str(error)) from error


@dataclass(frozen=True)
class _RewindApplication:
    app_id: str
    address: str
    data_chat: bool

    def directory(self) -> BuildDirectory:
        try:
            return BuildDirectory(self.address, os.stat(self.address))
        except OSError as error:
            raise WorktreeChanged("The original application directory is unavailable") from error


async def _rewind_application(db: Database, session_id: str, *, writing: bool) -> _RewindApplication | None:
    """Resolve the original App role independently of the enclosing Git root."""
    async with db.transaction(write=False) as tx:
        if writing:
            await require_application_writable(tx, session_id)
        owner = await writer_application(tx, session_id)
        if owner is None:
            return None
        app_id, app_dir = owner
        data_chat = await writer_role(tx, session_id, app_id) == "data"
    return _RewindApplication(app_id, data_dir_for(app_dir) if data_chat else app_dir, data_chat)


async def _recover_revert_directory(
    db: Database, original: RevertState,
) -> BuildDirectory | None:
    app = await _rewind_application(db, original.id, writing=False)
    if app is None:
        if original.app_id is None:
            return None
        raise WorktreeChanged("The original application is no longer available")
    if app.app_id != original.app_id or original.app_role != ("data" if app.data_chat else "code"):
        raise WorktreeChanged("The original application binding changed")
    directory = app.directory()
    return directory


class ForkingMixin(SessionManagerBase):

    async def _validate_fork_replay(self, candidate: Session, messages: list[MessageContent]) -> None:
        from .handoff import recheck_replay_scope

        assert self.db is not None
        async with self.db.configuration_lock:
            agent = await self._load_agent(candidate)
        connectors = await self._load_connectors(agent)
        config = self._run_config(candidate, agent, connectors)
        try:
            credential = await self.read_credential_for_validation(
                config.credential_id, backend=candidate.backend, user_id=candidate.user_id)
        except CredentialBindingError as error:
            raise ForkError(str(error), reason="fork_credential_unavailable", status_code=400) from error
        try:
            replay = await recheck_replay_scope(self.db, messages, user_id=candidate.user_id)
            get_harness(candidate.backend).validate_replay(
                config, fork_helpers.wrap_for_fork_replay("x" * 4096, replay), candidate.working_dir, credential)
        except McpMountConflict as error:
            raise ForkError(str(error), reason="mcp_mount_conflict", status_code=400) from error
        except ValueError as error:
            raise ForkError(
                f"Fork history cannot fit with 4096 bytes of new-input reserve: {error}",
                reason="replay_capacity_exceeded", status_code=400,
            ) from error

    def _fork_hooks(
        self, owner: SessionOwner, fork: Session, metadata: dict[str, Any],
        directory: CopyDirectory | None = None,
    ) -> ForkHooks:
        async def checkpoint(artifact: ForkCheckpoint) -> None:
            assert self.db is not None
            metadata["native_fork"] = dict(artifact)
            serialized = json.dumps(metadata)
            identity = artifact.get("thread_id") if artifact["phase"] == "created" else None
            await self.db.update_session_field(fork.id, fork_metadata=serialized, claude_session_id=identity)
            if fork is not owner.session:
                # Only an unpublished copy candidate needs a cleanup hint.
                fork.fork_metadata, fork.claude_session_id = serialized, identity

        @asynccontextmanager
        async def manage(backend: HarnessRun) -> AsyncIterator[None]:
            await owner.call_runtime(OwnForkProcess(backend))
            try:
                yield
            finally:
                if owner.failed:
                    retirement = await self._failed_owner_retirement(owner)
                else:
                    retirement = await owner.call_runtime(RetireProcess(backend, "fork_finished"))
                if retirement is not None:
                    await asyncio.shield(retirement)

        cwd = ForkCwd(str(fd_path(directory.target)), directory.require_current) if directory is not None else None
        return ForkHooks(checkpoint, manage, fork.id, fork.user_id, cwd)

    async def _require_unambiguous_transcript(self, parent: Session) -> None:
        ambiguous = ((await self.db.message_sequence_state(parent.id))[2] != 0
                     if self.db else parent._transcript_integrity != "ok")
        if ambiguous:
            raise _duplicate_transcript_error()

    async def _recover_incomplete_forks(self) -> None:
        """Sweep forks left mid-saga by a crash (session-rewind.md §5.6.7).
        Startup requires the complete scan before recovering individual rows.
        Dispatch on `fork_status`:
          - 'initializing': PURGE in order — (1) call the harness cleanup hook
            so backend-specific artifacts go via the harness (no reach into
            ~/.claude/projects/ here); on cleanup failure leave the row for the
            next boot to retry idempotently; (2) only after cleanup succeeds,
            delete the row + copied messages.
          - 'reverting': retain the history until evidence covers the original
            Git writer, then finalize without repeating the file effects.
            A pending publication can only be compensated. Refusal is final
            even if the original directory becomes available again.
        Idempotent — safe on every boot."""
        if self.db is None:
            return
        rows = await self.db.load_incomplete_forks()
        for row in rows:
            fork_id = row["id"]
            status = row["fork_status"]
            if status == "initializing":
                # A retained recovery row is evidence of incomplete artifacts,
                # not an installed session, even when cleanup cannot finish.
                incomplete = self.sessions.pop(fork_id, None)
                if incomplete is not None:
                    self._session_removed(incomplete)
                recovery = None
                try:
                    harness = get_harness(row["backend"])
                    saved_metadata = row["fork_metadata"]
                    metadata = {} if saved_metadata is None else json.loads(saved_metadata)
                    if not isinstance(metadata, dict):
                        raise ValueError("Malformed fork metadata; retain recovery material")
                    artifact = read_fork_checkpoint(metadata["native_fork"]) if "native_fork" in metadata else None
                    eff_cred_id = row.get("credential_id")
                    if "cleanup_credential_id" in metadata:
                        # A saved null identifies the host login.
                        eff_cred_id = metadata["cleanup_credential_id"]
                        if eff_cred_id is not None and (not isinstance(eff_cred_id, str) or not eff_cred_id):
                            raise ValueError("Malformed fork cleanup credential; retain recovery material")
                    elif artifact is None and not eff_cred_id and row["defaults_source"] == "agent" and row.get("agent_id"):
                        # Saved pre-native copies still use the legacy lookup.
                        eff_cred_id = await self.db.get_agent_credential_id(row["agent_id"], row.get("user_id"))
                    # For an unpinned native fork, the adapter must corroborate
                    # the saved session binding or the host against its checkpoint.
                    # Artifact lookup can use an owned binding whose login has lapsed.
                    cred = await self.resolve_credential_by_id(
                        eff_cred_id,
                        backend=harness.profile.backend,
                        context=f"fork recovery {fork_id}",
                        require_auth=False,
                        user_id=row.get("user_id"),
                    )
                    hooks = None
                    if artifact is not None:
                        recovery = Session(id=fork_id, name="Incomplete fork cleanup", working_dir=row["working_dir"],
                            backend=row["backend"], user_id=row["user_id"], agent_id=row["agent_id"],
                            origin="fork", fork_status="initializing", fork_metadata=saved_metadata,
                            claude_session_id=row["resume_id"])
                        recovery_owner = self._session_owner(recovery)
                        hooks = self._fork_hooks(recovery_owner, recovery, metadata)
                    await harness.cleanup_incomplete_fork_artifacts(
                        row["working_dir"], row["resume_id"], fork_id,
                        credential=cred, artifact=artifact, hooks=hooks,
                    )
                    remove_copy(row["working_dir"], row["user_id"], fork_id, metadata)
                    await self.db.delete_session(fork_id, initializing_fork=True)
                except Exception:
                    logger.exception(
                        "fork %s: cleanup failed; leaving "
                        "'initializing' for next boot",
                        fork_id,
                    )
                    continue
                finally:
                    if recovery is not None:
                        self._session_removed(recovery)
                logger.info("fork %s: purged incomplete (initializing) saga", fork_id)
            elif status != "refused":
                original = RevertState.from_row(row)
                if status == "pending":
                    assert original.fork_revert_record is not None
                    await self._retry_rewind_restore(partial(
                        self.db.retain_fork_revert, original, original.fork_revert_record,
                    ))
                    continue
                scope = self._git_writer_scope
                if status != "retired" and (scope is None or not scope.covers_previous({
                    "installation": original.revert_installation, "invocation": original.revert_invocation,
                })):
                    self.sessions.pop(fork_id, None)
                    continue
                metadata = json.loads(original.fork_metadata or "{}")
                record = json.loads(original.fork_revert_record or "{}")
                self._record_interrupted_revert(fork_id, record)
                result, details = self._revert_fields(
                    original.forked_from_session_id, original.fork_after_seq + 1, metadata, record,
                )
                pending = None
                try:
                    directory = await self._retry_rewind_restore(partial(
                        _recover_revert_directory, self.db, original,
                    ))

                    def require_directory(state=original, app=directory) -> None:
                        if app is not None:
                            _require_app_directory(app, state.working_dir)
                        require_rewind_worktree(state.working_dir, state.binding)

                    pending = await self._retry_rewind_restore(partial(
                        self.db.finish_fork_revert, original, result, require_current_directory=require_directory,
                    ))
                    admission = await self._retry_rewind_restore(partial(
                        self.db.admit_fork_revert, pending, require_directory,
                    ))
                except WorktreeChanged:
                    await self._retry_rewind_restore(partial(self.db.retain_fork_revert, pending or original, result))
                else:
                    await self._retry_rewind_restore(partial(self.db.publish_fork_revert, admission, details))

    @staticmethod
    def _record_interrupted_revert(fork_id: str, record: dict[str, Any]) -> None:
        if record.get("status") in {"completed", "refused", "failed", "unknown_post_crash"}:
            return
        record.setdefault("ran", True)
        record.setdefault("files", [])
        record.setdefault("stash_ref", None)
        record.setdefault("refused_reason", None)
        record.update(status="unknown_post_crash", error=(
            "Fork file revert was interrupted. Inspect `git status` and "
            f"`git stash list` for 'octopus: pre-fork stash {fork_id}'."
        ))

    @staticmethod
    def _revert_fields(
        parent_label: str, message_number: int, metadata: dict[str, Any], record: dict[str, Any],
    ) -> tuple[str, str]:
        metadata = metadata.copy()
        metadata["first_turn_note"] = fork_helpers.render_first_turn_note(
            parent_label=parent_label, n=message_number,
            summary=metadata.get("side_effect_summary", {}), revert_record=record,
        )
        return json.dumps(record), json.dumps(metadata)

    @staticmethod
    def _retirement_pending() -> ForkError:
        return ForkError(
            "The original Git execution has not been confirmed retired",
            reason="git_retirement_pending", status_code=409,
        )

    async def _install_reverted_fork(
        self, db: Database, fork: Session, original: RevertState, *, parent_label: str, message_number: int,
        metadata: dict[str, Any], record: dict[str, Any], worktree: Worktree, interrupted: bool = False,
    ) -> bool:
        result, details = self._revert_fields(parent_label, message_number, metadata, record)

        def require_directory() -> None:
            worktree.require_current(fork.working_dir)

        pending_details = admission = None
        while True:
            try:
                async with self._agent_lifecycle_lock if interrupted else nullcontext(), db.configuration_lock:
                    admit = not interrupted or (
                        not self._admission_closed and fork.agent_id not in self._closed_agents
                    )
                    if pending_details is None:
                        pending_details = await db.finish_fork_revert(
                            original, result, require_current_directory=require_directory,
                        )
                    if admission is None:
                        admission = await db.admit_fork_revert(
                            pending_details, require_directory,
                        )
                    disposition = await db.publish_fork_revert(admission, details)
                    archived, application_deleting, fork.credential_id, fork.configuration_version = disposition
                    fork.fork_revert_record = result
                    fork.fork_metadata = details
                    fork.fork_status = "ready"
                    if admit and not archived:
                        fork._admission_closed = application_deleting
                        self.sessions[fork.id] = fork
                        self._session_owner(fork)
                    return not archived
            except WorktreeChanged:
                await self._retry_rewind_restore(partial(db.retain_fork_revert, pending_details or original, result))
                if interrupted:
                    return False
                raise
            except DatabaseBusy:
                # BEGIN never acquired the write. Keep the original result
                # and retry only this commit, without replaying any Git work.
                await asyncio.sleep(0.05)

    async def _finish_interrupted_revert(
        self, db: Database, fork: Session, worktree: Worktree, original: RevertState, *,
        execution: asyncio.Task[GitResult] | None, timed_out: bool, file_operation: bool,
        stash: StashObservation | None,
        parent_label: str, message_number: int, metadata: dict[str, Any], record: dict[str, Any],
        write_holder: Any = None,
    ) -> None:
        try:
            # The partial observation can retain a verified stash identity.
            # Its file result is still unknown until recovery records the outcome.
            record.pop("status", None)
            partial = record.copy()
            if stash is not None and stash.verify:
                partial["stash_ref"] = None
            if file_operation and not partial.get("ran"):
                partial.pop("ran", None)
            try:
                saved = json.dumps(partial)
                original = await db.observe_fork_revert(original, saved)
                fork.fork_revert_record = saved
            except DatabaseBusy:
                # Optional partial observation. The original owner still holds
                # the record for the required terminal commit.
                pass
            except Exception:
                logger.exception("Could not save partial Git observation for fork %s", fork.id)
            if execution is not None:
                observed = await asyncio.shield(execution)
                fork_helpers.record_git_result(record, replace(observed, timed_out=timed_out),
                                               file_operation=file_operation, stash=stash)
            self._record_interrupted_revert(fork.id, record)
            async with worktree_lock(worktree):
                await self._install_reverted_fork(
                    db, fork, original, parent_label=parent_label, message_number=message_number, metadata=metadata, record=record,
                    worktree=worktree, interrupted=True,
                )
        finally:
            if write_holder is not None and self._application_manager is not None:
                apps = self._application_manager

                async def release_after_git_exit() -> None:
                    # Even cancellation during the optional write must join
                    # the original Git owner. A failed or cancelled execution
                    # supplies no exit proof and keeps the directory sealed.
                    if execution is not None:
                        await asyncio.shield(execution)
                    await apps.release_write_holder(write_holder)

                await complete_cleanup(release_after_git_exit())

    async def fork_session(
        self, parent_id: str, rewind_to_msg_seq: int, *,
        revert_files: bool = False, label: str | None = None,
        user_id: str | None = None,
    ) -> Session:
        parent = self.get_session(parent_id, user_id)
        if parent is None:
            raise ForkError(f"Session {parent_id} not found", reason="parent_not_found", status_code=404)
        await self._require_unambiguous_transcript(parent)

        async def rewind() -> Session:
            worktree = worktree_for(parent.working_dir)
            with ExitStack() as relationship:
                async with worktree_lock(worktree):
                    if await worktree_blocked(self.input_database(), worktree):
                        raise self._retirement_pending()
                    settle = relationship.enter_context(self._session_relationship(parent_id).changing())
                    original, fork = await self._prepare_rewind(
                        parent_id, rewind_to_msg_seq, revert_files=revert_files, label=label,
                        user_id=user_id, worktree=worktree,
                    )
                try:
                    await self._archive_original(original, successor=fork, settle_relationship=settle)
                except Exception:
                    logger.exception("fork %s is ready; parent %s archive did not complete", fork.id, parent_id)
                return fork

        try:
            return await self._run_agent_operation(parent.agent_id, rewind)
        except WorktreeChanged as exc:
            raise ForkError(str(exc), reason="fork_worktree_changed", status_code=409) from exc
        except DuplicateMessageSequences as exc:
            raise _duplicate_transcript_error() from exc
        except ValueError as exc:
            raise ForkError(str(exc), reason="agent_admission_closed", status_code=409) from exc

    async def _rewind_target(self, parent: Session, seq: int, *, preview: bool) -> dict[str, Any]:
        target = None
        if self.db is None:
            await self._require_unambiguous_transcript(parent)
        else:
            try:
                target = await self.db.read_rewind_target(parent.id, seq, preview=preview)
            except DuplicateMessageSequences as error:
                raise _duplicate_transcript_error() from error
        if target is None:
            raise ForkError(
                f"No message at seq {seq} in session {parent.id}",
                reason="invalid_rewind_seq",
                status_code=400,
            )
        if target["role"] != "user":
            raise ForkError(
                f"Message at seq {seq} is not a user message",
                reason="target_not_user_message",
                status_code=400,
            )
        return target

    async def _prepare_rewind(
        self,
        parent_id: str,
        rewind_to_msg_seq: int,
        *,
        worktree: Worktree,
        revert_files: bool = False,
        label: str | None = None,
        user_id: str | None = None,
    ) -> tuple[Session, Session]:
        """Fork `parent_id` by rewinding to *before* the user message at
        `seq=rewind_to_msg_seq` and re-spawning as a new branch
        (session-rewind.md §5.1). Returns the new fork Session. The saga is
        ordered (NOT a single transaction — SQLite rollback can't undo FS/git):
        validate → lock+`_forking` → snapshot+capacity → DB-only insert → stamp replay
        metadata → optional safe-revert. Rewind replays product messages;
        native history copying belongs to the separate full-copy operation."""

        # Scoped, and through the same error as a missing parent: "belongs to
        # somebody else" must be indistinguishable from "does not exist", or the
        # difference between the two is an id oracle (multi-tenancy.md §5).
        parent = self.get_session(parent_id, user_id)
        if parent is None:
            raise ForkError(
                f"Session {parent_id} not found",
                reason="parent_not_found",
                status_code=404,
            )

        # 1. Validate the target user message (loaded for EVERY M, incl. M=0 —
        #    it supplies the prefilled prompt + the git anchor for revert).
        M = rewind_to_msg_seq
        target = await self._rewind_target(parent, M, preview=False)
        fork_after_seq = M - 1
        prefilled_prompt = (
            target["content"] if isinstance(target["content"], str) else ""
        )

        try:
            if self.session_is_executing(parent):
                raise ForkError(
                    "Parent session has an active turn",
                    reason="fork_blocked_parent_turn_active", status_code=409,
                )
            owner = self._session_owner(parent)
            source = await owner.call_runtime(ReserveFork(True))
        except (ForkError, BackendForkNotSupported, SessionOwnerUnavailable):
            # Rejected reservations skip classification. History damage still
            # takes precedence over a busy or unavailable parent.
            assert self.db is not None
            await self.db.load_messages(parent_id)
            raise
        reservation_held = True
        rewind_holder: Any = None
        fork_id = uuid.uuid4().hex[:12]
        try:
            require_rewind_worktree(source.working_dir, source.rewind_binding, worktree=worktree)
            assert self.db is not None  # The reservation retains its database binding.
            try:
                app = await _rewind_application(self.db, parent.id, writing=revert_files)
            except ApplicationDeleting as error:
                raise ForkError(str(error), reason="application_busy", status_code=409) from error
            if revert_files and app is not None:
                from ..app_backends import BackendPauseError
                from ..applications import ApplicationError

                if app.data_chat or self._application_manager is None:
                    try:
                        directory = app.directory()
                        _require_app_directory(directory, source.working_dir)
                    except WorktreeChanged as error:
                        raise ForkError(str(error), reason="application_busy", status_code=409) from error
                else:
                    try:
                        rewind_holder = await self._application_manager.acquire_rewind_write_lease(
                            app.app_id, source.working_dir, parent,
                        )
                    except ApplicationError as error:
                        raise ForkError(str(error), reason="application_busy", status_code=error.status_code) from error
                    except BackendPauseError as error:
                        raise ForkError(str(error), reason="backend_pause_failed", status_code=409) from error
                    directory = rewind_holder.rewind_directory
                    assert directory is not None

                # Only code writers need a pause. Both roles must retain
                # their registered address through every Git effect.
                worktree = replace(worktree, require_binding=partial(
                    _require_app_directory, directory, source.working_dir,
                ))
            summary = await fork_helpers.classify_side_effects(self.db, parent_id, M, backend=source.backend)
            metadata: dict[str, Any] = {
                "prefilled_prompt": prefilled_prompt,
                "side_effect_summary": summary,
                "fork_label": label,
                "first_turn_note": fork_helpers.render_first_turn_note(
                    parent_label=source.name, n=M, summary=summary),
            }
            role = ("data" if app.data_chat else "code") if app else None
            unverified = await verify_reserved_acp_history(self, owner, source, fork_after_seq)
            snapshot = await self.db.snapshot_fork_messages(parent_id, fork_after_seq)
            copied = [MessageContent(**row) for row in snapshot.messages]
            if (retained := snapshot.acp_history_unverified) is not None:
                unverified = retained
            if unverified is not None:
                metadata["acp_history_unverified"] = unverified
            candidate = replace(source, id=fork_id, claude_session_id=None,
                                fork_metadata=json.dumps(metadata), _run=ActiveRun())
            await self._validate_fork_replay(candidate, copied)
            # 5. DB-only transaction: insert fork row + copied messages.
            assert self.db is not None  # Fork reservation and compensation retain the binding.
            now = datetime.now(UTC).isoformat()
            # A fork is a rewind, not a sibling branch: it inherits the
            # parent's exact name so it slots into the sidebar as the original
            # session (the parent is archived below). An explicit `label` still
            # wins when the caller wants a distinct name.
            fork_name = label or source.name
            app_id = await self.db.create_fork_session(
                fork_id=fork_id,
                name=fork_name,
                working_dir=source.working_dir,
                created_at=now,
                parent_id=parent_id,
                backend=source.backend,
                model=source.model,
                reasoning_effort=source.reasoning_effort,
                service_tier=source.service_tier,
                defaults_source=source.defaults_source,
                user_id=source.user_id,
                agent_id=source.agent_id,
                credential_id=source.credential_id,
                resume_id=None,
                fork_after_seq=fork_after_seq,
                message_snapshot=snapshot, rewind_identity=worktree.identity,
                expected_app_id=app.app_id if app else None, app_role=role,
            )
            fork = Session(
                id=fork_id,
                name=fork_name,
                working_dir=source.working_dir,
                created_at=now,
                credential_id=source.credential_id,
                model=source.model,
                reasoning_effort=source.reasoning_effort,
                service_tier=source.service_tier,
                defaults_source=source.defaults_source,
                agent_id=source.agent_id,
                app_id=app_id,
                origin="fork",
                backend=source.backend,
                user_id=source.user_id,
                forked_from_session_id=parent_id,
                fork_after_seq=fork_after_seq,
                fork_status="initializing",
                rewind_binding=RewindBinding(worktree.identity, None) if worktree.identity else None,
            )
            # Copied M messages (seq 0..M-1); next assigned seq is M.
            fork.restore_message_state(len(copied), M, 0)

            # Stamp replay metadata before promoting the candidate to ready.
            fork.fork_metadata = candidate.fork_metadata
            fork.fork_needs_replay = True
            await self.db.update_session_field(
                fork_id, fork_metadata=fork.fork_metadata, fork_needs_replay=True
            )
            if revert_files:
                scope = self._git_writer_scope
                app_identity = (directory.identity.st_dev, directory.identity.st_ino) if app is not None else None
                original = RevertState(
                    id=fork_id, user_id=fork.user_id, agent_id=fork.agent_id, backend=fork.backend,
                    working_dir=fork.working_dir, forked_from_session_id=parent_id, fork_after_seq=fork_after_seq,
                    app_id=app_id, app_role=role, fork_status="initializing", fork_metadata=fork.fork_metadata,
                    fork_revert_record=None, rewind_device=worktree.identity[0] if worktree.identity else None,
                    rewind_inode=worktree.identity[1] if worktree.identity else None,
                )

                async def begin_revert(db: Database) -> None:
                    # Keep the committed identity even when complete_cleanup propagates cancellation.
                    nonlocal original
                    original = await db.begin_fork_revert(
                        original, root=str(worktree.path), app_identity=app_identity,
                        installation=scope.installation if scope else None, invocation=scope.invocation if scope else None,
                        require_current_directory=lambda: worktree.require_current(fork.working_dir),
                    )
                    fork.rewind_binding = original.binding
                    fork.fork_status = "reverting"

                progress: dict[str, Any] = {"ran": False}
                try:
                    await complete_cleanup(begin_revert(self.db))
                    with git_scope(worktree, self.db, parent.id):
                        record = await fork_helpers.safe_revert_files(
                            source.working_dir, summary["agent_touched_paths"], target.get("git_head"),
                            target.get("git_status_clean"), fork_id, target.get("git_ignored_baseline"),
                            worktree=worktree, progress=progress,
                        )
                except (GitRetirementPending, asyncio.CancelledError) as error:
                    pending = error if isinstance(error, (GitRetirementPending, GitRetirementCancelled)) else None
                    transferred_holder = rewind_holder
                    rewind_holder = None
                    self._own_task(asyncio.create_task(
                        self._finish_interrupted_revert(
                            self.db, fork, worktree, original, execution=pending.execution if pending else None,
                            timed_out=pending.timed_out if pending else False,
                            file_operation=pending.file_operation if pending else False,
                            stash=pending.stash if pending else None,
                            parent_label=source.name, message_number=M, metadata=metadata, record=progress,
                            write_holder=transferred_holder,
                        ),
                        name=f"fork-revert-retirement-{fork.id}",
                    ))
                    if isinstance(error, GitRetirementPending):
                        raise self._retirement_pending() from error
                    raise
                if not await complete_cleanup(self._install_reverted_fork(
                    self.db, fork, original, parent_label=source.name, message_number=M, metadata=metadata, record=record,
                    worktree=worktree,
                )):
                    raise ForkError("The fork was archived during file revert", reason="fork_archived", status_code=409)
            else:
                db = self.db

                async def admit_rewind() -> None:
                    def require_directory() -> None:
                        worktree.require_current(source.working_dir)

                    promoted = False
                    try:
                        if await worktree_blocked(db, worktree):
                            raise self._retirement_pending()
                        async with db.configuration_lock:
                            binding = await db.finish_rewind_fork(fork_id, require_current_directory=require_directory)
                            promoted = True
                            require_directory()
                            fork.credential_id, fork.configuration_version = binding
                            fork.fork_status = "ready"
                            self.sessions[fork_id] = fork
                            self._session_owner(fork)
                    except (WorktreeChanged, ForkError):
                        await db.delete_session(fork_id, initializing_fork=not promoted)
                        raise

                await complete_cleanup(admit_rewind())

            # The installed successor is now capturable by application deletion.
            # External archive must obey this reservation until this point too.
            await self._release_session_reservation(owner, ReserveFork(False))
            reservation_held = False

            return parent, fork
        finally:
            try:
                if rewind_holder is not None and self._application_manager is not None:
                    await complete_cleanup(self._application_manager.release_write_holder(rewind_holder))
            finally:
                if reservation_held and self.sessions.get(parent.id) is parent:
                    await complete_cleanup(self._release_session_reservation(owner, ReserveFork(False)))

    @staticmethod
    def _fork_copy_dest(src_working_dir: str, fork_id: str, user_id: str | None) -> str:
        """Plan a readable, unique copy location without touching the filesystem."""
        name = os.path.basename(os.path.normpath(src_working_dir)) or "session"
        return str(fork_copy_root(user_id) / f"{name}-{fork_id}")

    def _fork_allocation_lock(self, user_id: str | None) -> asyncio.Lock:
        lock = self._fork_allocation_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._fork_allocation_locks[user_id] = lock
        return lock

    @staticmethod
    async def _check_fork_git_layout(source: Path, destination: Path) -> None:
        try:
            await complete_cleanup(asyncio.to_thread(require_independent_git_layout, source, destination))
        except GitLayoutError as error:
            raise ForkError(
                f"The Git layout cannot be copied independently: {error}. "
                "Use a self-contained working directory.",
                reason="unsupported_git_layout", status_code=409,
            ) from error

    async def duplicate_session(
        self, parent_id: str, *, label: str | None = None,
        user_id: str | None = None,
    ) -> Session:
        parent = self.get_session(parent_id, user_id)
        if parent is None:
            raise ForkError(f"Session {parent_id} not found", reason="parent_not_found", status_code=404)
        await self._require_unambiguous_transcript(parent)
        try:
            return await self._run_agent_operation(
                parent.agent_id, lambda: self._duplicate_session(parent_id, label=label, user_id=user_id),
            )
        except DuplicateMessageSequences as exc:
            raise _duplicate_transcript_error() from exc
        except ValueError as exc:
            raise ForkError(str(exc), reason="agent_admission_closed", status_code=409) from exc

    async def _duplicate_session(
        self,
        parent_id: str,
        *,
        label: str | None = None,
        user_id: str | None = None,
    ) -> Session:
        """`/fork`: duplicate `parent_id` at HEAD onto an INDEPENDENT full copy
        of its working directory (session-fork.md). The new session carries
        the parent's whole conversation and continues it at the copied path; the
        PARENT is left untouched (not archived). Distinct from `fork_session`
        (/rewind), which rewinds to a message and archives the parent."""

        parent = self.get_session(parent_id, user_id)
        if parent is None:
            raise ForkError(
                f"Session {parent_id} not found",
                reason="parent_not_found", status_code=404,
            )
        # Same idle guard as fork_session — a copy of a mid-turn workspace would
        # be inconsistent, and the resume artifact needs a settled transcript.
        if self.session_is_executing(parent):
            raise ForkError("Parent session has an active turn",
                            reason="fork_blocked_parent_turn_active", status_code=409)
        owner = self._session_owner(parent)
        source = await owner.call_runtime(ReserveFork(True))
        harness = get_harness(source.backend)

        fork_id = uuid.uuid4().hex[:12]
        resume_id_hint = str(uuid.uuid4())
        directory = ExitStack()
        allocation = AsyncExitStack()
        try:
            await allocation.enter_async_context(self._fork_allocation_lock(parent.user_id))
            dest = os.path.abspath(os.path.expanduser(self._fork_copy_dest(
                source.working_dir, fork_id, parent.user_id,
            )))
            # Resolve existing ancestors too: a symlink in the target's parent
            # can put an apparently separate copy back inside the source tree.
            source_path = Path(source.working_dir).resolve()
            dest_path = Path(dest).resolve()
            if dest_path == source_path or dest_path.is_relative_to(source_path):
                raise ForkError(
                    "The copy destination must be outside the source working directory",
                    reason="invalid_copy_destination", status_code=400,
                )
            try:
                location = directory.enter_context(CopyLocation.planned(Path(dest), parent.user_id))
                confine(str(dest_path), user_id=parent.user_id,
                        extra_roots=await self._owner_extra_roots(parent.user_id))
            except (OSError, ForkDirectoryError, WorkspaceError) as error:
                raise ForkError(str(error), reason="invalid_copy_destination", status_code=400) from error
            await self._check_fork_git_layout(source_path, dest_path)
            # Snapshot the transcript after reserving the parent against turns:
            # loading it earlier risks a fast turn slipping in between the read
            # and the guard, which would copy a post-turn working dir against a
            # pre-turn message list. With the guard held, both are consistent.
            # Sequence statistics alone cannot reject damaged nonfinal rows.
            # Release the validated history before constructing the copy snapshot.
            assert self.db is not None
            messages = await self.db.load_messages(parent_id)
            message_count = len(messages)
            last_seq = max((message["seq"] for message in messages), default=-1)
            del messages
            # Resolve the EFFECTIVE credential (session override, else agent's)
            # only to locate the backend's on-disk transcript store for the copy
            # + cleanup — Codex needs its CODEX_HOME; Claude needs none (→ None).
            # require_auth=False: the rollout must be locatable even if the login
            # later lapses. Fork preparation makes no model inference call;
            # a native backend may use management RPCs to copy its history.
            eff_cred_id = source.credential_id
            if not eff_cred_id and source.defaults_source == "agent" and self.db is not None and source.agent_id:
                eff_cred_id = await self.db.get_agent_credential_id(source.agent_id, source.user_id)
            parent_cred = await self.resolve_credential_by_id(
                eff_cred_id, backend=harness.profile.backend,
                context=f"fork {parent.id}", require_auth=False,
                user_id=source.user_id,
            )

            now = datetime.now(UTC).isoformat()
            fork_name = label or f"{parent.name} (fork)"
            # The fork's metadata, written at INSERT so it survives a prepare
            # failure: `full_copy`/`duplicated_from` drive the UI, and
            # `cleanup_credential_id` pins the FORK-TIME effective credential so
            # the startup sweep finds the right CODEX_HOME even if the agent's
            # credential later changes. For directory-backed credentials, null
            # records the host login.
            creation = uuid.uuid4().hex
            fork_meta_dict: dict[str, Any] = {
                "full_copy": True, "duplicated_from": parent.name,
                "copy_layout": location.layout, "copy_creation": creation, "copy_delivery_pending": True,
            }
            unverified = await verify_reserved_acp_history(self, owner, source, last_seq)
            # A rejected opening may have allocated a thread without ever
            # installing the copied transcript. Such a thread is not a source.
            parent_resume_id = None if source.fork_needs_replay else source.claude_session_id
            replay_snapshot = None
            if (harness.profile.fork_copy is None or source.fork_needs_replay
                    or (not parent_resume_id and harness.profile.preflight_fork_without_native_id)):
                replay_snapshot = await self.db.snapshot_fork_messages(parent_id, last_seq)
                if (retained := replay_snapshot.acp_history_unverified) is not None:
                    unverified = retained
            if unverified is not None:
                fork_meta_dict["acp_history_unverified"] = unverified
            if harness.profile.credential_style == "home_dir":
                fork_meta_dict["cleanup_credential_id"] = eff_cred_id
            fork_meta = json.dumps(fork_meta_dict)
            fork = Session(
                id=fork_id, name=fork_name, working_dir=dest, created_at=now,
                claude_session_id=resume_id_hint, credential_id=source.credential_id,
                agent_id=parent.agent_id, origin="fork", backend=source.backend,
                model=source.model, reasoning_effort=source.reasoning_effort, service_tier=source.service_tier,
                defaults_source=source.defaults_source, user_id=parent.user_id,
                forked_from_session_id=parent_id, fork_after_seq=last_seq,
                fork_metadata=fork_meta, fork_status="initializing",
            )
            if replay_snapshot is not None:
                await self._validate_fork_replay(fork, [MessageContent(**row) for row in replay_snapshot.messages])
            # 1. Commit recovery responsibility before any directory copy.
            #    fork_after_seq = last_seq is the replay cutoff (it's also what
            #    HISTORY_REPLAY backends inject on turn 1 — so it MUST stay set,
            #    or the duplicate would continue with no copied context). The UI
            #    distinguishes a full copy from a rewind via fork_metadata's
            #    `full_copy` flag.
            await self.db.create_fork_session(
                fork_id=fork_id, name=fork_name, working_dir=dest,
                created_at=now, parent_id=parent_id, backend=source.backend,
                model=source.model,
                reasoning_effort=source.reasoning_effort,
                service_tier=source.service_tier,
                defaults_source=source.defaults_source,
                user_id=parent.user_id,
                agent_id=parent.agent_id, credential_id=source.credential_id,
                resume_id=resume_id_hint, fork_after_seq=last_seq,
                fork_metadata=fork_meta,
                message_snapshot=replay_snapshot,
                inherit_application=False,
            )
            fork.restore_message_state(message_count, last_seq + 1, 0)

            # The copy starts in a private slot while the logical cwd is vacant.
            # The committed receipt proves which private and installed objects
            # this saga may use or retire.
            try:
                owned = directory.enter_context(location.create(creation))
            except ForkDirectoryError as error:
                raise ForkError(str(error), reason="invalid_copy_destination", status_code=409) from error
            except OSError as error:
                if isinstance(error, CopyDestinationExists):
                    # Exclusive installation found an existing entry.
                    await self.db.delete_session(fork_id, initializing_fork=True)
                else:
                    try:
                        remove_copy(dest, parent.user_id, fork_id, fork_meta_dict)
                    except (OSError, ForkDirectoryError):
                        logger.exception("fork %s: allocation outcome retained for recovery", fork_id)
                    else:
                        await self.db.delete_session(fork_id, initializing_fork=True)
                raise ForkError(
                    f"Failed to allocate the working directory: {error}",
                    reason="copy_failed", status_code=500,
                ) from error
            await allocation.aclose()
            fork_meta_dict["owned_copy_dir"] = owned.receipt()
            fork.fork_metadata = json.dumps(fork_meta_dict)
            # Storage failure is not a copy failure: do not compensate a write
            # whose COMMIT is unconfirmed through a second mutation path.
            await self.db.update_session_field(fork_id, fork_metadata=fork.fork_metadata)

            # 2. Build the copy privately and install its cwd, then prepare the native transcript
            #    with the WHOLE conversation as genuine context — no history
            #    replay dumped into the first prompt (session-fork.md). On a
            #    backend/parent with no transcript yet, the harness returns
            #    needs_replay=True and we fall back to the replay path.
            native_started = False
            finishing = False
            try:
                try:
                    # Cancellation ends this command only after its original
                    # thread exits. Neither compensation nor reservation release
                    # can race a writer still populating the destination.
                    owned.require_staged()
                    await complete_cleanup(asyncio.to_thread(owned.copy_from, source_path))
                    owned.install()
                except ForkDirectoryError:
                    raise
                except Exception as error:
                    raise ForkError(
                        f"Failed to copy the working directory: {error}",
                        reason="copy_failed", status_code=500,
                    ) from error
                owned.require_current()
                await self._check_fork_git_layout(Path(dest), Path(dest))
                owned.require_current()
                native_started = True
                artifact = await harness.prepare_fork_copy(
                    parent_working_dir=parent.working_dir,
                    parent_resume_id=parent_resume_id,
                    parent_credential=parent_cred,
                    dest_working_dir=dest,
                    new_resume_id=resume_id_hint,
                    hooks=self._fork_hooks(owner, fork, fork_meta_dict, owned),
                )
                async with self.db.configuration_lock:
                    finishing = True
                    binding = await self.db.finish_full_copy_fork(
                        fork_id, artifact.resume_id, artifact.needs_replay, owned.require_current,
                    )
                    try:
                        # The bound cwd must still name this copy at admission.
                        owned.require_current()
                    except ForkDirectoryError:
                        await self.db.retract_full_copy(fork_id, fork.fork_metadata)
                        raise
                    fork.credential_id, fork.configuration_version = binding
                    fork.claude_session_id = artifact.resume_id
                    fork.fork_needs_replay = artifact.needs_replay
                    fork.fork_metadata = live_fork_metadata(fork.fork_metadata)
                    fork.fork_status = "ready"
                    self.sessions[fork_id] = fork
                    self._session_owner(fork)
            except BaseException as failure:
                if finishing and not isinstance(failure, ForkDirectoryError):
                    # A failed or cancelled storage wait does not prove rollback.
                    raise
                # Retire artifacts, then the owned directory, then its recovery
                # row. Failed cleanup retains responsibility for the next boot.
                try:
                    self.db.health.require_healthy()
                    if native_started:
                        await harness.cleanup_incomplete_fork_artifacts(
                            dest, fork.claude_session_id, fork_id, credential=parent_cred,
                            artifact=(read_fork_checkpoint(fork_meta_dict["native_fork"])
                                      if "native_fork" in fork_meta_dict else None),
                            hooks=self._fork_hooks(owner, fork, fork_meta_dict),
                        )
                    remove_copy(dest, parent.user_id, fork_id, fork_meta_dict)
                    await self.db.delete_session(fork_id, initializing_fork=True)
                except ForkDirectoryError:
                    logger.exception("fork %s: directory ownership could not be verified", fork_id)
                except Exception:
                    logger.exception(
                        "fork %s: cleanup failed; leaving row + copied "
                        "dir for next-boot retry",
                        fork_id,
                    )
                    raise
                if isinstance(failure, ForkDirectoryError):
                    raise ForkError(str(failure), reason="invalid_copy_destination", status_code=409) from failure
                raise

            # 5. Parent is left untouched (NOT archived). Announce the new fork
            #    so other tabs add it.
            await self._broadcast({
                "type": "session_forked",
                "parent_session_id": parent_id,
                "fork_session_id": fork.id,
                "name": fork.name,
            }, user_id=parent.user_id)
            # If the process exits before recording delivery, startup must
            # check the saved binding or use this fork's own admitted input.
            await self.db.acknowledge_full_copy_delivery(fork.id)
            return fork
        finally:
            directory.close()
            await allocation.aclose()
            if self.sessions.get(parent.id) is parent:
                await self._release_session_reservation(owner, ReserveFork(False))

    async def fork_preview(
        self,
        parent_id: str,
        rewind_to_msg_seq: int,
        user_id: str | None = None,
    ) -> dict[str, Any]:
        """Run the side-effect classifier + revert preflight for the popover
        WITHOUT committing anything (session-rewind.md §5.6.2). Powers
        `GET /api/sessions/{id}/fork-preview`."""
        parent = self.get_session(parent_id, user_id)
        if parent is None:
            raise ForkError(
                f"Session {parent_id} not found",
                reason="parent_not_found",
                status_code=404,
            )
        M = rewind_to_msg_seq
        target = await self._rewind_target(parent, M, preview=True)
        if parent._pending_input_history is not None or parent.fork_needs_replay:
            try:
                await self._session_owner(parent).call_runtime(CheckRewindHistory())
            except ForkError as error:
                if error.reason == "fork_blocked_parent_turn_active":
                    assert self.db is not None
                    await self.db.load_messages(parent_id)
                raise
        summary = await fork_helpers.classify_side_effects(self.db, parent_id, M, backend=parent.backend)
        try:
            worktree = worktree_for(parent.working_dir)
            require_rewind_worktree(parent.working_dir, parent.rewind_binding, worktree=worktree)
        except WorktreeChanged as error:
            raise ForkError(str(error), reason="fork_worktree_changed", status_code=409) from error
        async with worktree_lock(worktree):
            blocked = await worktree_blocked(self.input_database(), worktree)
            available = False
            reason: str | None = str(self._retirement_pending())
            if not blocked:
                try:
                    await self.input_database().require_application_session_writable(parent.id)
                    with git_scope(worktree, self.input_database(), parent.id):
                        available, reason, _dirty = await fork_helpers.safe_revert_preflight(
                            parent.working_dir, summary["agent_touched_paths"], target.get("git_head"),
                            target.get("git_status_clean"), target.get("git_ignored_baseline"),
                        )
                except GitRetirementPending:
                    blocked = True
                except ApplicationDeleting as error:
                    blocked, reason = True, str(error)
        return {
            "rewind_to_msg_seq": M,
            "prefilled_prompt": (
                target["content"] if isinstance(target["content"], str) else ""
            ),
            "side_effect_summary": summary,
            "revert": {"available": available, "refused_reason": reason},
            "can_fork": not blocked and get_harness(parent.backend).can_fork,
        }

    async def fork_ancestor_ids(self, session_id: str) -> list[str]:
        """The `forked_from_session_id` chain above `session_id` (nearest
        first), including archived rows. Consume each link once even for a cycle."""
        if self.db is None:
            return []
        return [parent for parent, _ in await self.db.fork_ancestors(session_id)]

    async def fork_descendant_ids(self, session_id: str) -> list[str]:
        """Visit each parent's children once in breadth-first order, including archives."""
        if self.db is None:
            return []
        children: dict[str, list[str]] = {}
        for parent, child in await self.db.fork_descendant_links(session_id):
            children.setdefault(parent, []).append(child)
        out: list[str] = []
        frontier = [session_id]
        while frontier:
            frontier = [child for sid in frontier for child in children.pop(sid, [])]
            out.extend(frontier)
        return out

    async def _fork_attachment_source(self, session_id: str, attachment_id: str, *, user_id: str) -> Path | None:
        """Authorize only the ancestry prefix actually needed to find a file."""
        if self.db is None:
            return None
        for ancestor_id, owner_id in await self.db.fork_ancestors(session_id):
            if owner_id is None:
                # Deleted parents are valid dangling links, not permission to
                # guess the owner of files beyond this point.
                return None
            if owner_id != user_id:
                raise AttachmentError("invalid attachment ancestor owner")
            path = get_attachment_path(ancestor_id, attachment_id, user_id=user_id)
            if path is not None:
                return path
        return None

    async def _blit_attachments_to_descendant_forks(self, session_id: str) -> None:
        """Before a session's row is removed, materialize into each
        descendant fork's own dir any attachment file the fork references only
        by metadata (session-rewind.md §5.5) — keeping the read-time
        fallback valid after this parent is gone."""
        if self.db is None:
            return
        descendants = await self.fork_descendant_ids(session_id)
        if not descendants:
            return
        from ..attachments import blit_attachment

        binding = await self.db.get_session_binding(session_id)
        if binding is None:
            # The original delete committed after materializing these files.
            # A retry may still owe the post-commit hooks.
            return
        owner_id = binding["user_id"]
        if owner_id is None:
            raise ValueError("The session has no attachment owner")
        for fork_id in descendants:
            # Even a descendant with no attachments must pass history validation
            # before its parent can be deleted.
            msgs = await self.db.load_messages(fork_id)
            for m in msgs:
                for att in m.get("attachments") or []:
                    aid = att.get("id")
                    if not aid:
                        continue
                    if await self.db.get_session_owner(fork_id) != owner_id:
                        raise ValueError("The attachment descendant has a different owner")
                    src = get_attachment_path(fork_id, aid, user_id=owner_id)
                    if src is None:
                        src = await self._fork_attachment_source(fork_id, aid, user_id=owner_id)
                    if src is not None:
                        await asyncio.to_thread(blit_attachment, fork_id, src, user_id=owner_id)
                    else:
                        raise ValueError("The descendant attachment has no retained source")
