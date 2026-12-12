"""Owner-authorized verification of a retired AGY input group."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import TYPE_CHECKING

from ..aio import complete_cleanup
from ..db.transaction import OptionalReadBudgetExceeded
from ..file_viewer import WorkingDirectoryUnavailable, open_session_working_directory
from ..harness import HarnessRun, RunConfig, get_harness
from ..harness.antigravity_history import (
    HISTORY_LOAD_TIMEOUT,
    AcpHistoryDriver,
    AcpHistoryReplay,
)
from ..harness.events import HarnessPreparationError
from ..workspace import WorkspaceError, paths_for
from .client_submissions import require_retired_writers
from .runtime_types import PreviousWriterUnconfirmed

if TYPE_CHECKING:
    from .base import Session, SessionManagerBase
    from .owner import SessionOwner


class _HistoryAuthorityChanged(ValueError):
    pass


async def _require_load_directory(manager: SessionManagerBase, source: Session) -> list[str]:
    from ..workspace import decode_extra_roots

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
) -> list[str] | None:
    from .owner_runtime import OwnHistoryProbe, ReleaseHistoryProbe, RetireProcess

    db = manager.input_database()
    members = await db.read_acp_history_members(source.id, root, after_seq)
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
    driver = AcpHistoryDriver(profile, AcpHistoryReplay(root, commitments))

    def require_observation() -> None:
        require_current()
        if owner.failed or observation.revoked:
            raise _HistoryAuthorityChanged()

    def bind_directory(fd: int) -> Callable[[], Awaitable[str]]:
        identity = os.fstat(fd)
        async def authorize() -> str:
            roots = await _require_load_directory(manager, source)
            require_observation()
            async with db.transaction(write=False) as tx:
                shared = await tx.fetch_one(
                    "SELECT 1 FROM sessions WHERE backend='antigravity-cli' AND claude_session_id=? AND id<>? LIMIT 1",
                    (root, source.id),
                )
            require_observation()
            if shared is not None:
                raise _HistoryAuthorityChanged()
            with open_session_working_directory(cwd, workspace, roots, expected=identity):
                return cwd
        run.bind_working_directory(fd, authorize)
        return authorize

    run = HarnessRun(replace(profile, new_driver=lambda _: driver), RunConfig(
        session_id=source.id, user_id=source.user_id, mcp_servers=[],
    ))
    run.bind_turn_deadline(deadline)
    observation = OwnHistoryProbe(run, request_id)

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
        require_current()
        await require_retired_writers(manager, source.id)
        roots = await _require_load_directory(manager, source)
        with open_session_working_directory(cwd, workspace, roots) as fd:
            authorize_directory = bind_directory(fd)
            if previous := owner.session._run.backend:
                await complete_cleanup(retire(previous))
            try:
                if not await complete_cleanup(owner.call_runtime(observation)):
                    return sorted(unresolved)
                try:
                    async with asyncio.timeout_at(deadline):
                        require_observation()
                        await run.start("", cwd)
                except (OSError, ValueError, TimeoutError, WorkspaceError, WorkingDirectoryUnavailable, RuntimeError):
                    return sorted(unresolved)
                finally:
                    if observation.claimed:
                        await complete_cleanup(retire(run))
                if run.protocol_issues or not driver.confirmed:
                    return sorted(unresolved)
                await authorize_directory()
                confirmed = await db.confirm_acp_history_members(
                    source.id, root, after_seq,
                    {input_id: commitments[input_id] for input_id in driver.confirmed if input_id in eligible},
                    require_current=require_observation,
                )
                for input_id in confirmed:
                    del unresolved[input_id]
            finally:
                # Acquisition may have completed as this task was cancelled.
                # Release only the observation admitted by this Owner.
                if observation.claimed and not owner.failed:
                    if run.retirement_state == "pending" or owner.session._run.backend is run:
                        await complete_cleanup(retire(run))
                    await complete_cleanup(owner.call_runtime(ReleaseHistoryProbe(observation)))
    except asyncio.CancelledError:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
    except (OSError, _HistoryAuthorityChanged, OptionalReadBudgetExceeded, PreviousWriterUnconfirmed,
            WorkspaceError, WorkingDirectoryUnavailable):
        pass
    return sorted(unresolved)


async def verify_reserved_acp_history(
    manager: SessionManagerBase, owner: SessionOwner, source: Session, after_seq: int | None, *,
    root: str | None = None,
) -> list[str] | None:
    if source.backend != "antigravity-cli":
        return None
    session = owner.session

    def require_current() -> None:
        if (owner.failed or not session._forking or session._fork_history_cancelled
                or manager.sessions.get(session.id) is not session
                or manager.session_deleting(session.id) or manager._admission_closed
                or session.claude_session_id != source.claude_session_id or session.backend != source.backend
                or session.working_dir != source.working_dir
                or session.configuration_version != source.configuration_version):
            raise _HistoryAuthorityChanged()

    try:
        if root is not None:
            roots = [root]
        elif after_seq is not None:
            roots = await manager.input_database().retained_acp_history_roots(source.id, after_seq)
        else:
            roots = []
        deadline = asyncio.get_running_loop().time() + HISTORY_LOAD_TIMEOUT
        reports = []
        for original_root in roots:
            if session._fork_history_cancelled or asyncio.get_running_loop().time() >= deadline:
                break
            report = await verify_acp_history(
                manager, owner, source, original_root, after_seq, require_current=require_current, deadline=deadline,
            )
            if report is not None:
                reports.append(report)
        return sorted({input_id for report in reports for input_id in report}) if reports else None
    except HarnessPreparationError as error:
        if error.error_code != "native_retirement_failed":
            raise
        from .base import ForkError

        raise ForkError(str(error), reason="native_retirement_failed", status_code=409) from error
