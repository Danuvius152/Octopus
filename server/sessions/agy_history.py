"""Owner-authorized verification of a retired AGY input group."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from ..aio import complete_cleanup
from ..conversation_handoff import (
    ConversationHandoffAuthorityChanged,
    ConversationHandoffReadIncomplete,
    unconfirmed_history_writers,
)
from ..db.applications import require_application_writable
from ..db.base import ConfigurationGuard
from ..db.sessions import retained_history_roots
from ..db.transaction import OptionalReadBudgetExceeded, Transaction
from ..file_viewer import WorkingDirectoryUnavailable, open_session_working_directory
from ..harness import HarnessRun, RunConfig, antigravity_history, get_harness
from ..harness.antigravity_history import (
    AcpHistoryDriver,
    AcpHistoryReplay,
)
from ..harness.events import HarnessPreparationError
from ..workspace import WorkspaceError, decode_extra_roots, paths_for
from .client_submissions import require_retired_writers
from .runtime_types import PreviousWriterUnconfirmed

if TYPE_CHECKING:
    from ..conversation_handoff import HandoffVerification
    from .base import Session, SessionManagerBase
    from .owner import SessionOwner


class _HistoryAuthorityChanged(ValueError):
    pass


def history_guard(
    manager: SessionManagerBase, source: Session, root: str | None, *,
    require_current: Callable[[], None], require_directory: Callable[[list[str]], None],
    require_owner: Callable[[Transaction], Awaitable[None]], deadline: float | None,
) -> ConfigurationGuard:
    """Bind one effect to its database grants and recheck mutable facts at dispatch."""
    roots: list[str] | None = None

    async def authorize(tx: Transaction) -> None:
        nonlocal roots
        row = await tx.fetch_one(
            "SELECT u.extra_roots FROM sessions s JOIN users u ON u.id=s.user_id "
            "JOIN agents a ON a.id=s.agent_id AND a.user_id=u.id "
            "WHERE s.id=? AND s.user_id=? AND s.agent_id=? AND s.backend='antigravity-cli' "
            "AND s.working_dir=? AND s.configuration_version=? AND NOT s.archived "
            "AND u.disabled_at IS NULL AND NOT a.archived AND NOT a.deletion_pending "
            "AND NOT EXISTS (SELECT 1 FROM sessions other WHERE other.backend=s.backend "
            "AND other.claude_session_id=? AND other.id<>s.id)",
            (source.id, source.user_id, source.agent_id, source.working_dir, source.configuration_version, root),
        )
        if row is None:
            raise _HistoryAuthorityChanged()
        await require_application_writable(tx, source.id)
        await require_owner(tx)
        roots = decode_extra_roots(row[0])

    def check() -> None:
        if (roots is None or source.agent_id in manager._closed_agents or manager._admission_closed
                or manager.session_deleting(source.id)):
            raise _HistoryAuthorityChanged()
        require_directory(roots)
        require_current()

    return ConfigurationGuard(check, authorize, lock_deadline=deadline)


async def write_history_control(manager: SessionManagerBase, guard: ConfigurationGuard, write: Callable[[], None]) -> None:
    async with manager.input_database().transaction(write=True) as tx:
        assert guard.authorize is not None
        await guard.authorize(tx)
        if tx.cancelled is not None:
            raise tx.cancelled
        guard.check()
        try:
            write()
        except OSError as error:
            # A pipe failure is not a storage failure.
            raise RuntimeError("History control could not be written") from error


async def _require_load_directory(manager: SessionManagerBase, source: Session) -> list[str]:
    assert source.user_id is not None
    await manager.require_active_agent(source.agent_id)
    user = await manager.input_database().get_viewer_run_user(
        source.user_id, None, source.backend, token_hash=None, credential_use=None,
    )
    if user is None:
        raise _HistoryAuthorityChanged()
    return decode_extra_roots(user["extra_roots"])


async def verify_acp_history(
    manager: SessionManagerBase, owner: SessionOwner, source: Session, root: str, after_seq: int | None, *,
    require_current: Callable[[], None],
    request_id: str | None = None, deadline: float | None = None,
    handoff: HandoffVerification | None = None,
) -> list[str] | None:
    from .owner_runtime import OwnHistoryProbe, ReleaseHistoryProbe, RetireProcess

    db = manager.input_database()
    loop = asyncio.get_running_loop()
    end = loop.time() + antigravity_history.HISTORY_LOAD_TIMEOUT
    if deadline is not None:
        end = min(end, deadline)
    try:
        async with asyncio.timeout_at(end):
            members = await db.read_acp_history_members(source.id, root, after_seq)
    except TimeoutError:
        return None
    if not members:
        return None
    unresolved = {input_id: member.installation for input_id, member in members.items()
                  if member.retained and (member.installation is None or member.installation.state == "unknown")}
    commitments = {input_id: member.installation for input_id, member in members.items()
                   if member.installation is not None}
    eligible = {input_id for input_id in unresolved if input_id in commitments and members[input_id].response_observed}
    if not eligible or source.user_id is None:
        return sorted(unresolved)

    cwd = source.working_dir
    workspace = paths_for(source.user_id).workspace
    profile = get_harness("antigravity-cli").profile
    driver = AcpHistoryDriver(profile, AcpHistoryReplay(root, commitments), end)
    caller = asyncio.current_task()
    session = owner.session

    def require_observation() -> None:
        require_current()
        if (owner.failed or owner.stop_waiting or observation.revoked or session._admission_closed
                or session._dispatch_paused or manager.sessions.get(source.id) is not session
                or loop.time() >= end or caller is None or caller.cancelling()):
            raise _HistoryAuthorityChanged()

    async def require_owner(tx: Transaction) -> None:
        if not await tx.fetch_one(
            "SELECT 1 FROM sessions WHERE id=? AND claude_session_id IS ?",
            (source.id, source.claude_session_id),
        ):
            raise _HistoryAuthorityChanged()
        if request_id is not None:
            if not await tx.fetch_one(
                "SELECT 1 FROM client_submissions WHERE session_id=? AND request_id=? AND execution_owner=request_id "
                "AND execution_generation=? AND execution_state='running' AND json_extract(payload,'$.previous_native_id')=?",
                (source.id, request_id, manager._dispatch_generation, root),
            ):
                raise _HistoryAuthorityChanged()
        elif after_seq is not None:
            async with tx.optional_read(0.2):
                if root not in await retained_history_roots(tx, source.id, after_seq):
                    raise _HistoryAuthorityChanged()
        elif root != source.claude_session_id:
            raise _HistoryAuthorityChanged()
        if not observation.claimed and await unconfirmed_history_writers(
            tx, manager, source.id, preparing_request=request_id,
        ):
            raise _HistoryAuthorityChanged()

    def require_directory(roots: list[str]) -> None:
        with open_session_working_directory(cwd, workspace, roots, expected=identity):
            pass

    async def require_control(tx: Transaction) -> None:
        await require_owner(tx)
        if handoff is not None:
            await handoff.recheck(tx)

    def guard(*, confirming: bool = False) -> ConfigurationGuard:
        # The confirmation transaction itself checks and advances the handoff revision.
        return history_guard(manager, source, root, deadline=end, require_current=require_observation,
                             require_directory=require_directory, require_owner=require_owner if confirming else require_control)

    async def authorize_claim(claim: Callable[[], None]) -> bool:
        try:
            async with asyncio.timeout_at(end):
                await write_history_control(manager, guard(), claim)
            return True
        except (ValueError, WorkingDirectoryUnavailable, WorkspaceError, TimeoutError,
                HarnessPreparationError, OptionalReadBudgetExceeded):
            return False

    async def authorize_directory() -> str:
        launch = guard()
        async with db.configuration_write(launch):
            pass
        launch.check()
        return cwd

    async def write_control(selected: str | None, write: Callable[[], None]) -> None:
        def checked_write() -> None:
            if selected != root or not observation.claimed or session._run.backend is not run:
                raise _HistoryAuthorityChanged()
            run.require_working_directory(cwd)
            write()

        await write_history_control(manager, guard(), checked_write)

    run = HarnessRun(replace(profile, new_driver=lambda _: driver), RunConfig(
        session_id=source.id, user_id=source.user_id, mcp_servers=[],
    ))
    run.bind_turn_deadline(end)
    run.bind_history_write(write_control)
    observation = OwnHistoryProbe(run, request_id, authorize_claim)

    async def retire(backend: HarnessRun) -> None:
        if backend.retirement_state != "proven" or owner.session._run.backend is backend:
            try:
                pending = await owner.call_runtime(RetireProcess(backend, "history_observation_finished"))
                await asyncio.shield(pending)
            except Exception:
                # The original Owner retains a failed resource for Manager
                # cleanup. The current preparation cannot grant a new write.
                raise HarnessPreparationError("Antigravity history process retirement is unconfirmed.",
                                              error_code="native_retirement_failed") from None

    try:
        async with asyncio.timeout_at(end):
            require_observation()
            await require_retired_writers(manager, source.id)
            roots = await _require_load_directory(manager, source)
        expected = handoff.snapshot.directory if handoff is not None else None
        with open_session_working_directory(cwd, workspace, roots, expected=expected) as fd:
            identity = os.fstat(fd)
            run.bind_working_directory(fd, authorize_directory)
            if previous := owner.session._run.backend:
                await complete_cleanup(retire(previous))
            try:
                if not await complete_cleanup(owner.call_runtime(observation)):
                    return sorted(unresolved)
                try:
                    async with asyncio.timeout_at(end):
                        require_observation()
                        await run.start("", cwd)
                except (OSError, ValueError, TimeoutError, RuntimeError):
                    return sorted(unresolved)
                finally:
                    if observation.claimed:
                        await complete_cleanup(retire(run))
                if run.protocol_issues or not driver.confirmed:
                    return sorted(unresolved)
                confirmed = await db.confirm_acp_history_members(
                    source.id, root, after_seq,
                    {input_id: commitments[input_id] for input_id in driver.confirmed if input_id in eligible},
                    require_current=guard(confirming=True), handoff=handoff,
                )
                for input_id in confirmed:
                    del unresolved[input_id]
            finally:
                # Acquisition may have completed as this task was cancelled.
                # Release only the observation admitted by this Owner.
                if observation.claimed and not owner.failed:
                    try:
                        if run.retirement_state == "pending" or owner.session._run.backend is run:
                            await complete_cleanup(retire(run))
                    finally:
                        await complete_cleanup(owner.call_runtime(ReleaseHistoryProbe(observation)))
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
    except (WorkspaceError, WorkingDirectoryUnavailable) as error:
        if handoff is not None:
            raise ConversationHandoffAuthorityChanged() from error
    except (OSError, _HistoryAuthorityChanged, OptionalReadBudgetExceeded, ConversationHandoffReadIncomplete,
            PreviousWriterUnconfirmed):
        pass
    return sorted(unresolved)


async def verify_reserved_acp_history(
    manager: SessionManagerBase, owner: SessionOwner, source: Session, after_seq: int | None, *,
    handoff: HandoffVerification | None = None,
) -> list[str] | None:
    if source.backend != "antigravity-cli":
        return None
    session = owner.session

    def require_current() -> None:
        if (owner.failed or not session._forking or session._fork_history_source is not source
                or manager.sessions.get(session.id) is not session
                or manager.session_deleting(session.id) or manager._admission_closed
                or session.claude_session_id != source.claude_session_id or session.backend != source.backend
                or session.working_dir != source.working_dir
                or session.configuration_version != source.configuration_version):
            raise _HistoryAuthorityChanged()

    try:
        deadline = asyncio.get_running_loop().time() + antigravity_history.HISTORY_LOAD_TIMEOUT
        if handoff is not None:
            assert handoff.snapshot.native_id is not None
            roots = [handoff.snapshot.native_id]
        elif after_seq is not None:
            roots = await manager.input_database().retained_acp_history_roots(source.id, after_seq)
        else:
            roots = []
        reports = []
        for original_root in roots:
            if session._fork_history_source is not source or asyncio.get_running_loop().time() >= deadline:
                break
            report = await verify_acp_history(
                manager, owner, source, original_root, after_seq, require_current=require_current, deadline=deadline,
                handoff=handoff,
            )
            if report is not None:
                reports.append(report)
        return sorted({input_id for report in reports for input_id in report}) if reports else None
    except HarnessPreparationError as error:
        if error.error_code != "native_retirement_failed":
            raise
        from .base import ForkError

        raise ForkError(str(error), reason="native_retirement_failed", status_code=409) from error
