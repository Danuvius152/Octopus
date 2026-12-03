"""Non-executing native history operations inside the existing fork saga.

The saga owns durable creation uncertainty and returned identity; HarnessRun
and its original supervisor own the short host, pipes and process group.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..config import settings
from ..diagnostics import diagnostic_text
from .codex import _cleanup_legacy_fork, _codex_sessions_dir
from .codex_app_server import (
    _REQUIRED_FEATURES,
    profile,
)
from .codex_history_driver import HistoryDriver
from .codex_rpc import NativeProtocolError, NativeRpcError
from .events import HarnessCredential
from .fork import ForkArtifact, ForkCheckpoint, ForkHooks
from .registry import get_harness
from .run import HarnessRun, RunConfig

logger = logging.getLogger(__name__)


async def _operate(working_dir: str, credential: HarnessCredential | None, hooks: ForkHooks,
                   operation: Callable[[HistoryDriver], Awaitable[dict[str, Any]]],
                   artifact: ForkCheckpoint, *, config_cwd: str | None = None) -> dict[str, Any]:
    selected = profile(get_harness("codex").profile)
    driver = HistoryDriver(selected, config_cwd or working_dir, operation)
    run = HarnessRun(replace(selected, new_driver=lambda _: driver), RunConfig(
        session_id=hooks.session_id, user_id=hooks.user_id, mcp_servers=[],
    ))
    try:
        if artifact.get("phase") == "created":
            # A new management host cannot inherit the previous host's proof.
            # Commit the closed gate before it can observe or change history.
            artifact["cleanup_allowed"] = False
            await hooks.checkpoint(artifact)
        try:
            async with hooks.manage(run):
                await run.start("", working_dir, credential=credential)
        finally:
            # ACK proves identity, not non-execution. Only the original host's
            # complete, trusted retirement can grant automatic compensation.
            # A failed checkpoint leaves the previously saved gate closed.
            if (artifact.get("phase") in {"created", "not_sent"} and run.retirement_state == "proven"
                    and not run.protocol_issues):
                artifact["cleanup_allowed"] = True
                await hooks.checkpoint(artifact)
        if run.protocol_issues:
            raise NativeProtocolError(f"Native history protocol failed: {run.protocol_issues}")
        if run.retirement_state != "proven":
            raise NativeProtocolError("Native history host retirement was not confirmed")
        return driver.result
    except BaseException as error:
        logger.error("Native history failed session=%s connection=%s\n%s\nstderr:\n%s",
                     hooks.session_id, driver.connection_generation, run.format_exception(error),
                     diagnostic_text(run.stderr_text, secrets=(settings.auth_token, credential.secret if credential else "")))
        raise


async def fork_copy(*, parent_working_dir: str, parent_resume_id: str | None, parent_credential: HarnessCredential | None = None,
                    dest_working_dir: str, new_resume_id: str, hooks: ForkHooks | None = None) -> ForkArtifact:
    if not parent_resume_id:
        return ForkArtifact(None, True)
    if hooks is None or hooks.cwd is None:
        raise ValueError("Native fork requires its original saga and bound directory")
    cwd = hooks.cwd
    cwd.require_current()
    home = str(_codex_sessions_dir(parent_credential).parent.resolve())
    state: ForkCheckpoint = {"transport": "app-server", "phase": "unknown", "cleanup_allowed": False, "home": home,
                             "source_thread_id": parent_resume_id}

    async def create(driver: HistoryDriver) -> dict[str, Any]:
        async def prepare(rpc_id: str) -> None:
            state["rpc_id"] = rpc_id
            state["connection_generation"] = driver.connection_generation
            await hooks.checkpoint(state)

        def verify() -> None:
            try:
                cwd.require_current()
            except Exception:
                # The check runs before the writer can send this request.
                state["phase"] = "not_sent"
                raise

        async def record_created(result: dict[str, Any]) -> None:
            thread = result.get("thread") or {}
            identity = thread.get("id")
            if not isinstance(identity, str) or not identity or identity == parent_resume_id:
                raise NativeProtocolError("Native fork returned no independent history identity")
            # Keep the exact creation identity even when the writer or later
            # site validation fails. Retirement still controls compensation.
            state["phase"] = "created"
            state["thread_id"] = identity
            state["path"] = thread.get("path")
            await hooks.checkpoint(state)

        result = await driver.request("thread/fork", {"threadId": parent_resume_id,
            "cwd": cwd.path, "approvalPolicy": "never", "sandbox": "danger-full-access",
            "config": _REQUIRED_FEATURES, "deferGoalContinuation": True, "excludeTurns": True},
            prepare=prepare, verify=verify, record_created=record_created)
        thread = result["thread"]
        path = thread.get("path")
        if (not isinstance(path, str) or not Path(path).resolve().is_relative_to(home)
                or result.get("cwd") != cwd.path or thread.get("cwd") != dest_working_dir):
            raise NativeProtocolError("Native fork returned a different store or working directory")
        return result

    # The app server loads startup configuration from its actual process cwd
    # before the handshake. Only explicit copy-scoped RPCs use the descriptor.
    result = await _operate(home, parent_credential, hooks, create, state, config_cwd=cwd.path)
    return ForkArtifact(result["thread"]["id"], False)


async def fork_cleanup(working_dir: str, resume_id_hint: str | None, fork_id: str, *, credential: HarnessCredential | None = None,
                       artifact: ForkCheckpoint | None = None, hooks: ForkHooks | None = None) -> None:
    if artifact is None:
        # Existing format-6 forks predate the native saga checkpoint. Only
        # retire their original, saved copy hint; no new fork uses file copy.
        await _cleanup_legacy_fork(working_dir, resume_id_hint, fork_id, credential=credential)
        return
    if hooks is None:
        raise NativeProtocolError("Native fork cleanup has no original resource owner")
    phase = artifact["phase"]
    if phase not in ("not_sent", "created"):
        raise NativeProtocolError("Native fork creation is unknown; retain the original recovery material")
    if artifact.get("cleanup_allowed") is not True:
        raise NativeProtocolError("Native fork has no confirmed non-executing retirement; retain the original recovery material")
    home = _codex_sessions_dir(credential).parent.resolve()
    if artifact["home"] != str(home):
        raise NativeProtocolError("Native fork cleanup has no verified history store")
    if phase == "not_sent":
        return
    identity, path = artifact.get("thread_id"), artifact.get("path")
    if (not isinstance(identity, str) or not identity or identity == artifact.get("source_thread_id")
            or not isinstance(path, str) or not Path(path).resolve().is_relative_to(home)):
        raise NativeProtocolError("Native fork cleanup has no verified independent artifact")

    async def remove(driver: HistoryDriver) -> dict[str, Any]:
        try:
            current = (await driver.request("thread/read", {"threadId": identity, "includeTurns": False}))["thread"]
        except NativeRpcError as error:
            if (error.error == {"code": -32600, "message": f"thread not found: {identity}"}
                    and not Path(path).exists()):
                return {}  # The exact original artifact is already absent.
            raise
        if (current.get("id") != identity or current.get("path") != path
                or current.get("cwd") != working_dir):
            raise NativeProtocolError("Native fork cleanup identity, path or ownership changed")
        # This never ran a turn, so it has no spawned subtree. Upstream checks
        # external references; a refusal retains this saga, without expanding it.
        return await driver.request("thread/delete", {"threadId": identity})

    # Recovery can resume after removing the copy directory. Cwd is part of
    # the saved thread identity, while the management host runs from its store.
    await _operate(str(home), credential, hooks, remove, artifact)
