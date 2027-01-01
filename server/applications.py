"""ApplicationManager — agent-built web apps (docs/implemented/applications.md).

An **application** is a directory of static files that one of the user's
agents wrote, served back under ``/apps/{id}/`` and rendered in the main pane
like a browser tab. The row owns three things:

  * the directory (allocated under ``settings.applications_dir``),
  * the *build session* — a normal ``Session`` with ``origin='application'``
    whose turns write the files (the same "reuse the session concept" trick
    delegations use for children),
  * a ``building | ready | failed`` status, derived from whether the
    entrypoint exists when a build turn ends.

Status is observed from the original build request's committed completion.
Broadcasts report progress; a failed notification does not erase the build
result. Requests typed straight into the build session use the same
completion observer as requests from the application view.
"""

from __future__ import annotations

import asyncio
import getpass
import hashlib
import hmac
import logging
import os
import re
import shutil
import stat
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AbstractAsyncContextManager, AsyncExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

from .agent_configuration import AgentConfigurationError
from .aio import complete_cleanup
from .app_writers import (
    EXIT_MESSAGE,
    WriterRecovery,
    pending_legacy_apps,
    read_writer_record,
    save_writer_record,
    writer_directory,
)
from .application_resources import (
    ApplicationResource,
    BuildDirectory,
    BuildRefused,
    application_resources,
    removal_order,
)
from .application_resources import data_dir_for as data_dir_for
from .application_resources import runtime_dir_for as runtime_dir_for
from .application_static import (
    discover_icon_src,
    entry_available,
    entry_icon_src,
    resolve_static_path,
    resolve_within,
)
from .config import settings
from .crypto import is_sha256_hexdigest
from .db.applications import (
    ApplicationNameConflict,
    ApplicationVisibilityField,
    BuildAdmission,
    writer_role,
)
from .db.base import (
    DatabaseAdmissionExpired,
    DatabaseBusy,
    DatabaseLockAdmission,
    DatabaseLockAdmissionClosed,
)
from .db.sessions import ApplicationEntryChanged, ApplicationEntryCheck
from .diagnostics import exception_diagnostic
from .execution_identity import boot_identity
from .fork_git import application_git_pending
from .knowledge import RequestRef
from .monitor.files import overlaps_metrics
from .sessions.runtime_types import SessionAdmissionClosed
from .sessions.submission import RequestCompletion
from .workspace import paths_for

if TYPE_CHECKING:
    from .database import Database
    from .service_scope import GitWriterScope
    from .session_manager import SessionManager
    from .sessions.base import Session

logger = logging.getLogger(__name__)

# Status values. `building` covers "a build turn is in flight"; the terminal
# pair is decided by whether the entrypoint file landed.
STATUS_BUILDING = "building"
STATUS_READY = "ready"
STATUS_FAILED = "failed"

DEFAULT_ENTRYPOINT = "index.html"


class ApplicationError(Exception):
    """Surface-level error carrying an HTTP status for the REST layer."""

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class ApplicationDeletedDuringCreation(ApplicationError):
    def __init__(self, app_id: str) -> None:
        super().__init__("Application was deleted during creation", status_code=409)
        self.app_id = app_id


def app_scope_token(app_id: str) -> str:
    """The credential an application's *backend* uses to reach Octopus.

    Derived, not stored: ``HMAC-SHA256(master_key, "app:<id>")``. It opens
    exactly one application's ``/apps/<id>/…`` surface and nothing else, which
    is what lets a backend hold a conversation with an agent without ever
    seeing a user's credential — the promise ``script_env`` makes by refusing
    to inherit the server's environment (application-backends.md §4).

    Keyed on the **master key** since accounts (multi-tenancy.md §7). It was
    keyed on `OCTOPUS_AUTH_TOKEN`, which is being retired — and more to the
    point, a token that belongs to a person is the wrong lifetime for a
    credential a *server process* holds: every running application backend
    would have been locked out the moment somebody changed their password.

    Still derived, so there is no new secret to store, back up or leak, and
    rotating the master key rotates every app's token with it.
    (app-agent-access.md §4)
    """
    from .crypto import master_key

    return hmac.new(
        master_key().encode("utf-8"),
        f"app:{app_id}".encode(),
        hashlib.sha256,
    ).hexdigest()


def is_app_scope_token(app_id: str, candidate: str | None) -> bool:
    """Constant-time check of a presented app token against `app_id`'s."""
    if not is_sha256_hexdigest(candidate):
        return False
    assert candidate is not None
    return hmac.compare_digest(app_scope_token(app_id), candidate)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def applications_root() -> str:
    """The managed root every application directory lives under. Expanded at
    call time (not import time) so tests and the e2e suite can repoint
    `OCTOPUS_APPLICATIONS_DIR` after Settings has been constructed."""
    return os.path.abspath(os.path.expanduser(settings.applications_dir))


def slugify(name: str) -> str:
    """Filesystem-safe, human-readable stem for an application directory."""
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return slug[:48] or "app"


def allocate_app_dir(name: str, app_id: str, user_id: str | None = None) -> str:
    """Allocate by immutable identity; the slug only makes the path readable.

    The stored path remains authoritative for existing apps. Missing code does
    not release that app's data, runtime or unfinished deletion responsibility.
    """
    root = (
        str(paths_for(user_id).applications) if user_id else applications_root()
    )
    os.makedirs(root, exist_ok=True)
    return os.path.join(root, f"{slugify(name)}--{app_id}")


def _application_resources(app_id: str, app_dir: str) -> tuple[ApplicationResource, ...]:
    try:
        return application_resources(app_dir)
    except OSError as error:
        raise ApplicationError(f"Application {app_id} resource cannot be resolved: {app_dir}: {error}",
                               status_code=409) from error


def _paths_overlap(left: str, right: str) -> bool:
    return os.path.commonpath((left, right)) in (left, right)


def backend_script(app_dir: str, name: str) -> str | None:
    """Path to `install.sh` / `start.sh` if the app ships an executable one.

    Presence of `start.sh` IS the declaration that an application has a
    backend — there is no manifest (application-backends.md §2). A file that
    isn't executable is reported as missing rather than run, so a
    `chmod`-forgotten script fails as "no backend" instead of as a confusing
    exec error.
    """
    if name not in ("install.sh", "start.sh"):
        raise ValueError(f"not a backend script: {name}")
    path = resolve_within(app_dir, name)
    if path is None or not os.path.isfile(path):
        return None
    return path if os.access(path, os.X_OK) else None


def has_backend(app_dir: str) -> bool:
    return backend_script(app_dir, "start.sh") is not None


def is_inside_root(path: str, user_id: str | None = None) -> bool:
    """True iff `path` resolves inside the managed applications root. Guards
    the delete path — a hand-edited `app_dir` must not be able to make us
    `rmtree` something outside our own tree."""
    root = os.path.realpath(str(paths_for(user_id).applications) if user_id else applications_root())
    target = os.path.realpath(path)
    return target != root and os.path.commonpath([root, target]) == root


def is_safe_relative_path(rel_path: str) -> bool:
    """Check entrypoints for NUL bytes and require a relative path without
    parent components before saving the configuration."""
    if not rel_path or "\x00" in rel_path or os.path.isabs(rel_path) or rel_path.startswith("/"):
        return False
    parts = PurePosixPath(rel_path).parts
    return bool(parts) and ".." not in parts and ".git" not in parts


_MAX_DEP_HASH_BYTES = 256 * 1024
_DEP_MANIFEST_NAMES = frozenset({
    "install.sh",
    "start.sh",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    "requirements.txt",
    "requirements-dev.txt",
    "pyproject.toml",
    "uv.lock",
    "poetry.lock",
    "Pipfile",
    "Pipfile.lock",
    "Cargo.toml",
    "Cargo.lock",
    "go.mod",
    "go.sum",
    "Gemfile",
    "Gemfile.lock",
    "composer.json",
    "composer.lock",
    "environment.yml",
    "setup.py",
    "setup.cfg",
})

type _DepFingerprint = tuple[tuple[int, int], bytes] | None


def _dependency_root(app_dir: str | int) -> tuple[int, int]:
    root = os.stat(app_dir)
    return root.st_dev, root.st_ino


async def _scan_dependencies(app_dir: str) -> _DepFingerprint:
    observed = await asyncio.to_thread(_dependency_snapshot, app_dir)
    # The alias may have moved after the worker finished. Check the root
    # on the event loop, with no yield before consuming the observation.
    try:
        if observed is not None and observed[0] == _dependency_root(app_dir):
            return observed
    except OSError:
        pass
    return None


def _dependency_snapshot(app_dir: str) -> _DepFingerprint:
    """Stream the source tree into a fixed-size install fingerprint.

    Include link targets without descending into linked directories.
    Use SHA-256 on backend scripts and common dependency manifests (ignoring
    mtime when hashed) and `(rel, size, mode, mtime_ns)` on other files so
    pure Q&A, failed, or cancelled turns keep `install.sh` cached.
    """
    def unavailable(error: OSError) -> None:
        # A partial walk cannot establish that the install inputs are unchanged.
        raise error

    try:
        fd = os.open(app_dir, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return None
    try:
        # A mutable alias can point elsewhere for just the duration of the
        # walk. Observe the identity and all content through the same handle.
        root = _dependency_root(fd)
        pinned = f"/proc/self/fd/{fd}"
        snapshot = hashlib.sha256()
        for dirpath, dirnames, filenames in os.walk(pinned, followlinks=False, onerror=unavailable):
            dirnames[:] = sorted(d for d in dirnames if d != ".git")
            links = [d for d in dirnames if os.path.islink(os.path.join(dirpath, d))]
            for name in sorted(filenames + links):
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, pinned)
                st = os.lstat(full)
                digest: str | None = None
                if stat.S_ISLNK(st.st_mode):
                    digest = hashlib.sha256(os.fsencode(os.readlink(full))).hexdigest()
                elif (name in _DEP_MANIFEST_NAMES and stat.S_ISREG(st.st_mode)
                        and st.st_size <= _MAX_DEP_HASH_BYTES):
                    hasher = hashlib.sha256()
                    with open(full, "rb") as fh:
                        while chunk := fh.read(65536):
                            hasher.update(chunk)
                    digest = hasher.hexdigest()
                snapshot.update(os.fsencode(rel) + b"\0")
                stamp = digest if digest is not None else str(st.st_mtime_ns)
                snapshot.update(f"{st.st_size}:{st.st_mode}:{stamp}\0".encode())
    except OSError:
        return None
    finally:
        os.close(fd)
    return root, snapshot.digest()


def _is_preparation_failure(row: dict[str, Any]) -> bool:
    error = row.get("error") or ""
    return row.get("status") == STATUS_FAILED and (
        error.startswith("failed to prepare the build session:")
        or error.startswith("Build admission is unconfirmed")
        or error.startswith("Build input was accepted")
    )


@dataclass
class _AppWriteLease:
    app_id: str
    app_dir: str
    user_id: str | None
    root_work_id: str | None
    caller: RequestRef | None
    # The last writer to retire may be a child process, long after its
    # parent released the execution holder. Keep queues with the pause.
    sessions: dict[str, Session] = field(default_factory=dict)
    released: asyncio.Event = field(default_factory=asyncio.Event)
    pause_token: object = None
    dep_fingerprint: _DepFingerprint = None
    holders: set[_AppWriteHolder] = field(default_factory=set)
    paused: bool = False
    releasing: bool = False


@dataclass(eq=False)
class _AppWriteHolder:
    lease: _AppWriteLease
    session_id: str
    request_id: str
    work_id: str | None
    is_root: bool
    released: bool = False
    rewind_directory: BuildDirectory | None = None


@dataclass
class _AppWriteWaiter:
    app_id: str
    session_id: str
    request_id: str
    work_id: str | None
    session: Session


@dataclass
class _PendingBackendHandoff:
    app_id: str
    app_dir: str
    user_id: str | None
    pause_token: object
    dep_fingerprint: _DepFingerprint
    sessions: dict[str, Session]
    reopening: asyncio.Task[None] | None = None


class ApplicationManager:
    """App-lifetime singleton; bound in main.py's lifespan."""

    BROADCAST_KEY = "application-manager"

    def __init__(self) -> None:
        self.session_mgr: SessionManager | None = None
        self.db: Database | None = None
        # Projection writers and finite application effects share per-App
        # coordination. No result or application status is copied into this map.
        self._build_updates: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # At most one entry observation per App under _build_updates.
        # A later writer can finish while this observation waits for SQLite.
        self._entry_observations: set[str] = set()
        # One notification owner per App. It rereads after subscribers return,
        # so a slow or reentrant subscriber cannot finish on an obsolete row.
        self._publications: dict[str, asyncio.Task[None]] = {}
        # Closing observer admission interrupts lock waits. The shutdown
        # writer retains the original receipt until it checks build eligibility.
        self._shutdown_builds: dict[tuple[str, str], RequestCompletion] = {}
        self._deletions: dict[str, tuple[bool, asyncio.Task[None]]] = {}
        # Allocation commits a row before releasing this lock; deletion keeps
        # the row's resource claim until all removals and row deletion finish.
        self._resource_updates = asyncio.Lock()
        # Cross-session write serialization per persistent App id.
        self._write_leases: dict[str, _AppWriteLease] = {}
        self._write_admissions: dict[str, dict[RequestRef, Session]] = {}
        self._write_waiters: dict[str, list[_AppWriteWaiter]] = {}
        self._pending_handoffs: dict[str, _PendingBackendHandoff] = {}

    async def recover_startup(
        self, session_mgr: SessionManager, db: Database, *, confirm: frozenset[str] = frozenset(),
        previous_writers_retired: bool = False, git_writer_scope: GitWriterScope | None = None,
        legacy_service: bool = False,
    ) -> None:
        """Called under the installation lock, before any producer or recovery delivery."""
        runtime = db.installation_runtime
        coverage = runtime / "coverage.json" if runtime is not None else None
        record = read_writer_record(coverage) if coverage else None
        previous = record or {}
        upgrading = coverage is not None and previous.get("handles") is not True
        # Only a pre-handle service already bound to these resources and a
        # verified empty unit can account for untracked legacy processes.
        legacy_retired = legacy_service and record is None and git_writer_scope is not None
        outstanding = pending_legacy_apps(previous)
        deferred = []
        pending = {}
        for row in await db.load_applications(include_archived=True):
            app_id = row["id"]
            if row.get("deletion") is not None:
                from .app_backends import backend_supervisor

                backend_supervisor.close_application(app_id)
            recovery = WriterRecovery(app_id, writer_directory(runtime, app_id, row["app_dir"]))
            ids, executions, tasks = await db.application_writer_facts(app_id)
            needs_legacy_check = (upgrading and not legacy_retired) or app_id in outstanding
            recovery.capture(row["app_dir"], executions, tasks, upgrading=needs_legacy_check,
                             coverage=previous, scope=git_writer_scope)
            if needs_legacy_check and recovery.inaccessible:
                deferred.append(app_id)
            pending[app_id] = recovery, ids
            if app_id in confirm:
                recovery.require_access()
                if recovery.live:
                    raise ValueError(f"Application {app_id} still has live writers: {sorted(recovery.live)}")
        if confirm - pending.keys():
            raise ValueError("Unknown application in --confirm-app-writers-exited")
        # Keep any legacy holds whose App marker could not be read or saved across
        # classification of old inputs and background tasks.
        handles: dict[str, Any] = {"handles": True}
        pending_scopes = {app_id: recovery.pending_scopes for app_id, (recovery, _) in pending.items()
                          if recovery.pending_scopes}
        if pending_scopes:
            handles["pending_scopes"] = pending_scopes
        if deferred:
            handles.update(pending_legacy=deferred, boot_id=boot_identity())
        if coverage is not None and upgrading:
            save_writer_record(coverage, handles)
        await session_mgr.initialize(db, previous_writers_retired=previous_writers_retired,
                                     git_writer_scope=git_writer_scope, defer_copy_delivery=True)
        db.blocked_app_writers.clear()
        db.retired_app_inputs.clear()
        for app_id, (recovery, ids) in pending.items():
            if recovery.inaccessible:
                continue
            git_pending = await application_git_pending(db, app_id, ids)
            if git_pending and app_id in confirm:
                raise ValueError(f"Application {app_id} still requires Git retirement")
            if git_pending:
                recovery.unresolved.add("git")
                recovery.save_marker()
            else:
                recovery.unresolved.discard("git")
        self.bind(session_mgr, db)
        for app_id, (recovery, _) in pending.items():
            if recovery.unresolved and app_id not in confirm:
                db.blocked_app_writers.add(app_id)
                continue
            if app_id in confirm:
                resources = sorted(recovery.unresolved)
                recovery.record_retirement(confirmed=True)
                recovery.require_access()
                pending_scopes.pop(app_id, None)
            db.retired_app_inputs.update(recovery.retired)
            current = await db.get_application(app_id)
            if current and current["deletion"] is None:
                if current["status"] == STATUS_BUILDING:
                    check = self._check_retired_entry(current)
                    await db.recover_application_build(
                        current, built=check.built, icon_src=check.icon_src, now=check.updated_at,
                    )
                else:
                    await self.recheck_application_entry(app_id)
            recovery.finish()
            if app_id in confirm:
                logger.warning("App writer exit confirmed app=%s operator=%s time=%s resources=%s",
                               app_id, getpass.getuser(), _now(), resources)
        if coverage is not None:
            save_writer_record(coverage, {**handles, "generation": session_mgr._dispatch_generation,
                                          "scope": vars(git_writer_scope) if git_writer_scope else None})

    def bind(self, session_mgr: SessionManager, db: Database) -> None:
        if self._shutdown_builds and (self.db is not db or self.session_mgr is not session_mgr):
            raise RuntimeError("Application shutdown still owns unconfirmed build projections")
        from .bg_tasks import bg_task_manager
        from .delegations import delegation_manager

        self.session_mgr = session_mgr
        self.db = db
        session_mgr._application_manager = self
        db.add_close_hook(self._join_deletions)
        session_mgr.on_broadcast(self.BROADCAST_KEY, self._on_broadcast, required=False)
        session_mgr.on_request_complete(self.BROADCAST_KEY, self._on_completion)
        bg_task_manager.on_work_retired(self.BROADCAST_KEY, self._on_work_retired)
        delegation_manager.on_work_retired(self.BROADCAST_KEY, self._on_work_retired)

    def shutdown(self) -> None:
        from .bg_tasks import bg_task_manager
        from .delegations import delegation_manager

        if self.session_mgr is not None:
            if self.session_mgr._application_manager is self:
                self.session_mgr._application_manager = None
            self.session_mgr.remove_broadcast(self.BROADCAST_KEY)
            self.session_mgr.remove_request_complete(self.BROADCAST_KEY)
        bg_task_manager.remove_work_retired(self.BROADCAST_KEY)
        delegation_manager.remove_work_retired(self.BROADCAST_KEY)

    def _require_db(self) -> Database:
        if self.db is None:
            raise ApplicationError("ApplicationManager not bound", status_code=500)
        return self.db

    async def _join_deletions(self) -> None:
        tasks = [task for _, task in self._deletions.values() if not task.done()]
        if tasks:
            await asyncio.gather(*(asyncio.shield(task) for task in tasks), return_exceptions=True)

    def require_writer_exit(self, app_id: str) -> None:
        if self.db and app_id in self.db.blocked_app_writers:
            raise ApplicationError(EXIT_MESSAGE, status_code=409)

    def require_writable(self, row: dict[str, Any]) -> None:
        self.require_writer_exit(row["id"])
        self._require_not_deleting(row)

    def _require_not_deleting(self, row: dict[str, Any]) -> None:
        if row.get("deletion") is not None:
            raise ApplicationError("Application deletion is unfinished; retry deletion", status_code=409)

    async def run_effect[T](
        self, app_id: str, user_id: str | None, operation: Callable[[], Awaitable[T]], *,
        after_commit: Callable[[T], Awaitable[None]] | None = None,
        entry_correction: bool = False,
    ) -> T:
        """Order a new effect against deletion; retain its actual exit owner."""
        from .users import owner_is_available

        if self.session_mgr is None:
            raise ApplicationError("ApplicationManager not bound", status_code=500)

        async def finish() -> T:
            row = await self.get_application(app_id, user_id)
            if row["user_id"] != user_id:
                raise ApplicationError("Application owner is unavailable", status_code=403)
            if app_id in self._deletions:
                raise ApplicationError("Application deletion is unfinished; retry deletion", status_code=409)
            async with self._build_updates.setdefault(app_id, asyncio.Lock()):
                row = await self.get_application(app_id, user_id)
                if entry_correction:
                    self._require_not_deleting(row)
                else:
                    self.require_writable(row)
                if app_id in self._deletions:
                    raise ApplicationError("Application deletion is unfinished; retry deletion", status_code=409)
                if row.get("user_id") != user_id or not await owner_is_available(self._require_db(), user_id):
                    raise ApplicationError("Application owner is unavailable", status_code=403)
                result = await operation()
            if after_commit is not None:
                await after_commit(result)
            return result

        task = asyncio.create_task(finish(), name=f"application-effect-{app_id}")
        self.session_mgr._own_task(task)
        return await asyncio.shield(task)

    async def _require_exclusive_resources(
        self, app_id: str, app_dir: str, user_id: str | None, *,
        allocating: bool = False, require_managed: bool = True, removing: bool = False,
    ) -> list[tuple[Path, bool]]:
        """Called under resource coordination immediately before filesystem effects."""
        resources = _application_resources(app_id, app_dir)
        paths = tuple(str(resource.content) for resource in resources if not removing or resource.present)
        links = {link for resource in resources for link in resource.links}
        if require_managed and any(not is_inside_root(path, user_id) for path in paths):
            raise ApplicationError(f"Application {app_id} resources are outside the managed account root: {paths}",
                                   status_code=409)
        for index, path in enumerate(paths):
            if any(_paths_overlap(path, other) for other in paths[index + 1:]):
                raise ApplicationError(f"Application {app_id} resources overlap within its own family: {paths}",
                                       status_code=409)
        rows = await self._require_db().load_applications(include_archived=True, user_id=user_id)
        for other in rows:
            if other["id"] == app_id:
                if allocating:
                    raise ApplicationError(f"Application {app_id} already owns resources: {other['app_dir']}", status_code=409)
                continue
            other_resources = _application_resources(other["id"], other["app_dir"])
            other_paths = tuple(str(resource.content) for resource in other_resources)
            other_aliases = {str(link) for resource in other_resources for link in resource.links}
            links.difference_update(Path(alias) for alias in other_aliases)
            for owned in other_paths:
                for path in paths:
                    if _paths_overlap(path, owned):
                        raise ApplicationError(
                            f"Application {app_id} resource {path} conflicts with application {other['id']} resource {owned}",
                            status_code=409,
                        )
            for alias in other_aliases:
                for path in paths:
                    if os.path.commonpath((path, alias)) == path:
                        raise ApplicationError(
                            f"Application {app_id} resource {path} contains application {other['id']} required link {alias}",
                            status_code=409,
                        )
        if allocating:
            for path in (app_dir, data_dir_for(app_dir), runtime_dir_for(app_dir)):
                if os.path.lexists(path):
                    raise ApplicationError(f"Application {app_id} resource already exists: {path}", status_code=409)
        # Account/installation ancestor aliases are access infrastructure, not
        # application-owned entries. Never unlink outside the managed tree.
        root = Path(str(paths_for(user_id).applications) if user_id else applications_root()).resolve()
        owned_links = {link for link in links if link != root and link.is_relative_to(root)}
        if require_managed and (any(overlaps_metrics(Path(path)) for path in paths)
                                or removing and any(overlaps_metrics(link) for link in owned_links)):
            raise ApplicationError(f"Application {app_id} overlaps instance metrics storage", status_code=409)
        return removal_order(resources, owned_links) if removing else []

    # ------------------------------------------------------------------ reads

    async def list_applications(
        self,
        *,
        include_archived: bool = False,
        only_archived: bool = False,
        user_id: str | None = None,
        include_latest_build: bool = False,
    ) -> list[dict[str, Any]]:
        return await self._require_db().load_applications(
            include_archived=include_archived,
            only_archived=only_archived,
            user_id=user_id,
            include_latest_build=include_latest_build,
        )

    async def get_application(
        self, app_id: str, user_id: str | None = None, *, include_latest_build: bool = False,
    ) -> dict[str, Any]:
        """One application, or a 404 — which is also the answer for one that
        belongs to another account (multi-tenancy.md §5).

        Every write below opens with this call, so passing the caller's account
        here is what scopes them all; a method that forgot would be a method
        that does not read its own row.
        """
        row = await self._require_db().get_application(
            app_id, user_id, include_latest_build=include_latest_build,
        )
        if row is None:
            raise ApplicationError("Application not found", status_code=404)
        return row

    # ----------------------------------------------------------------- create

    async def _read_created_application(
        self, app_id: str, *, include_latest_build: bool = False,
    ) -> dict[str, Any]:
        row = await self._require_db().get_application(
            app_id, include_latest_build=include_latest_build,
        )
        if row is None:
            raise ApplicationDeletedDuringCreation(app_id)
        return row

    async def create_application(
        self,
        *,
        name: str,
        description: str = "",
        agent_id: str,
        icon: str | None = None,
        instructions: str = "",
        entrypoint: str = DEFAULT_ENTRYPOINT,
    ) -> dict[str, Any]:
        """Keep preparation, notification and input handoff in one owned task."""
        db = self._require_db()
        if self.session_mgr is None:
            raise ApplicationError("ApplicationManager not bound", status_code=500)
        if not agent_id or await db.get_agent_identity(agent_id) is None:
            raise ApplicationError("Agent not found", status_code=404)
        task = asyncio.create_task(self._create_application(
            name=name, description=description, agent_id=agent_id, icon=icon,
            instructions=instructions, entrypoint=entrypoint,
        ), name="create-application")
        self.session_mgr._own_task(task)
        return await asyncio.shield(task)

    async def _create_application(
        self, *, name: str, description: str, agent_id: str, icon: str | None,
        instructions: str, entrypoint: str,
    ) -> dict[str, Any]:
        assert self.session_mgr is not None
        try:
            async with self.session_mgr.agent_operation(agent_id):
                row, session = await self._prepare_application(
                    name=name, description=description, agent_id=agent_id, icon=icon, entrypoint=entrypoint,
                )
        except (SessionAdmissionClosed, AgentConfigurationError) as error:
            raise ApplicationError(str(error), status_code=409) from error
        except ApplicationNameConflict as error:
            raise ApplicationError(
                f"An application named {name.strip()!r} already exists", status_code=409,
            ) from error

        # The original task retains the prepared app/session while subscribers
        # run outside agent registration. A subscriber can archive the builder
        # without waiting for the callback it is currently executing. Announce
        # creation before input, so a late building snapshot cannot undo ready.
        await self._publish_creation("application_created", row)
        if session is not None and row["status"] == STATUS_BUILDING:
            request_id = uuid.uuid4().hex
            handed_off = False
            try:
                async with self.session_mgr.agent_operation(agent_id, creates_session=False):
                    async with self._build_updates.setdefault(row["id"], asyncio.Lock()):
                        current = await self._read_created_application(row["id"], include_latest_build=True)
                        self.require_writable(current)
                        if current["session_id"] != session.id or any(
                            current[key] != row[key] for key in ("user_id", "agent_id", "app_dir")
                        ):
                            return current  # Another binding now owns the project.
                        _, directory = await self._require_build_project(current, session)
                        initialize = not await self._require_db().session_has_inputs(session.id)
                        with os.scandir(current["app_dir"]) as files:
                            initialize = initialize and next(files, None) is None
                        build = self._build_admission(current, session, directory, initialize=initialize)
                        if initialize:
                            prompt = self.compose_build_prompt(current, instructions)
                        else:
                            prompt = self.compose_change_prompt(current, f"{current['description']}\n{instructions}".strip())
                    # This exact identity can confirm acceptance after a lost
                    # waiter response. Absence never proves an unsent command.
                    handed_off = True
                    receipt = await self.session_mgr.start_message(
                        session.id, prompt, source="application", request_id=request_id, delivery_id=request_id, build=build,
                    )
                    if not receipt.accepted:
                        handed_off = False
                        raise ApplicationError("Session admission is closed; the build did not start", status_code=409)
            except ApplicationDeletedDuringCreation:
                raise
            except Exception as error:
                row = await self._fail_creation(
                    row["id"], session, error, request_id=request_id,
                    known_unaccepted=not handed_off or isinstance(
                        error, (SessionAdmissionClosed, AgentConfigurationError, BuildRefused),
                    ),
                )
                await self._publish_creation("application_updated", row)
        return await self._read_created_application(row["id"], include_latest_build=True)

    async def _prepare_application(
        self, *, name: str, description: str, agent_id: str, icon: str | None, entrypoint: str,
    ) -> tuple[dict[str, Any], Session | None]:
        """Prepare resources only while the builder's activity is registered."""
        db = self._require_db()
        if self.session_mgr is None:
            raise ApplicationError("ApplicationManager not bound", status_code=500)

        name = (name or "").strip()
        if not name:
            raise ApplicationError("Application name is required")
        # The agent's account owns the application and its resources.
        agent = await db.get_agent(agent_id) if agent_id else None
        if agent is None:
            raise ApplicationError("Agent not found", status_code=404)
        owner_id = agent.get("user_id")

        description = (description or "").strip()
        if not description:
            raise ApplicationError("Application description is required")

        entrypoint = (entrypoint or DEFAULT_ENTRYPOINT).strip()
        if not is_safe_relative_path(entrypoint):
            raise ApplicationError("entrypoint must be a path inside the app")

        app_id = uuid.uuid4().hex[:12]
        app_dir = allocate_app_dir(name, app_id, owner_id)
        now = _now()
        session = None
        created_dir = False
        persisted = False
        try:
            # Coordinate the first binding with followup build/delete writers.
            # create_session only prepares storage; notification stays outside.
            async with self._build_updates.setdefault(app_id, asyncio.Lock()):
                async with self._resource_updates:
                    await self._require_exclusive_resources(app_id, app_dir, owner_id, allocating=True)
                    os.mkdir(app_dir)  # A preexisting destination is never ours to clean.
                    created_dir = True
                    await db.save_application(
                        app_id=app_id,
                        name=name,
                        description=description,
                        icon=icon,
                        agent_id=agent_id,
                        session_id=None,
                        app_dir=app_dir,
                        entrypoint=entrypoint,
                        status=STATUS_BUILDING,
                        created_at=now,
                        updated_at=now,
                        user_id=owner_id,
                    )
                    persisted = True

                session = await self.session_mgr.create_session(
                    agent_id=agent_id,
                    name=f"Build: {name}",
                    working_dir=app_dir,
                    origin="application",
                    app_id=app_id,
                    backend=(agent.get("backend") or "claude-code"),
                )
                await db.update_application(app_id, session_id=session.id, updated_at=_now())

        except Exception as error:
            db.health.require_healthy()
            if not created_dir:
                raise
            stored = await db.get_application(app_id)
            if persisted and stored is None:
                raise ApplicationDeletedDuringCreation(app_id) from error
            if stored is None or (stored["user_id"], stored["app_dir"]) != (owner_id, app_dir):
                try:
                    async with self._resource_updates:
                        await self._require_exclusive_resources(app_id, app_dir, owner_id)
                        shutil.rmtree(app_dir)
                except FileNotFoundError:
                    if os.path.lexists(app_dir):
                        raise
                except OSError as cleanup:
                    raise ApplicationError(f"Application preparation failed: {error}; directory cleanup failed at {app_dir}: {cleanup}",
                                           status_code=500) from cleanup
                raise
            return await self._fail_creation(app_id, session, error, known_unaccepted=True), session
        return await self._read_created_application(app_id), session

    async def _fail_creation(
        self, app_id: str, session: Session | None, error: Exception, *, request_id: str | None = None,
        known_unaccepted: bool = False,
    ) -> dict[str, Any]:
        """Retain the original resources and defer confirmed input to its Owner."""
        db = self._require_db()
        db.health.require_healthy()
        logger.error("Application creation failed app=%s request=%s", app_id, request_id, exc_info=error)
        async with self._build_updates.setdefault(app_id, asyncio.Lock()):
            row = await self._read_created_application(app_id)
            if row.get("deletion") is not None or session is not None and row["session_id"] not in {None, session.id}:
                return row
            if request_id is not None and row["session_id"] is None:
                # Only preparation can still own an unbound session. After
                # notification the original binding has already been removed.
                return row
            if row["status"] != STATUS_BUILDING:
                return row  # A committed completion already owns this result.
            message = f"failed to prepare the build session: {error}"
            unavailable_request_id = None
            if request_id is not None and not known_unaccepted:
                message = f"Build admission is unconfirmed (request {request_id}); inspect the original session. {error}"
            if request_id is not None and session is not None:
                from .sessions.submission import observed_input_receipt

                original = await db.get_submission_for_request(session.id, request_id)
                if original is not None:
                    receipt = observed_input_receipt(original, session)
                    if receipt.accepted:
                        completion = receipt.completion
                        if completion is None or completion.state != "unavailable":
                            return row  # Original completion keeps its projection authority.
                        known_unaccepted = False
                        unavailable_request_id = request_id
                        message = f"Build input was accepted (request {request_id}), but its completion is unavailable; inspect the original session. {error}"
            fields = {"status": STATUS_FAILED, "error": message, "updated_at": _now()}
            if session is not None:
                fields["session_id"] = session.id
            projected = await db.project_application_terminal(
                row, fields, preparation_failure=True, unavailable_request_id=unavailable_request_id,
            )
            if projected is None:
                return await self._read_created_application(app_id)
        if known_unaccepted and session is not None:
            assert self.session_mgr is not None
            cleanup_error = None
            try:
                removed = await self.session_mgr.delete_session(session.id, only_empty_application=app_id)
            except Exception as cleanup:
                db.health.require_healthy()
                removed = False
                logger.exception("Failed to retire empty application session %s", session.id)
                cleanup_error = f"{message}; empty session {session.id} cleanup failed: {cleanup}"
            if removed or cleanup_error is not None:
                async with self._build_updates.setdefault(app_id, asyncio.Lock()):
                    row = await self._read_created_application(app_id)
                    if row["session_id"] == session.id and row.get("deletion") is None:
                        if removed:
                            await db.project_application_terminal(row, {"session_id": None}, preparation_failure=True)
                        elif all(row[key] == fields[key] for key in ("status", "error", "updated_at")):
                            await db.project_application_terminal(row, {"error": cleanup_error}, preparation_failure=True)
        return await self._read_created_application(app_id)

    async def _publish_creation(self, kind: str, row: dict[str, Any]) -> None:
        try:
            await self._broadcast_application(kind, row)
        except (Exception, asyncio.CancelledError):
            # A cancelled subscriber is a notification failure. The original
            # task still owns the prepared resources and input handoff.
            self._require_db().health.require_healthy()
            logger.exception("Application creation notification failed app=%s kind=%s", row["id"], kind)

    # ------------------------------------------------------------------ build

    async def _require_build_project(
        self, row: dict[str, Any], session: Session | None,
    ) -> tuple[dict[str, Any], BuildDirectory]:
        """Validate the registered family and builder before creating or addressing a session."""
        from .users import owner_is_available

        db = self._require_db()
        owner, agent_id, app_dir = row["user_id"], row["agent_id"], row["app_dir"]
        if not await owner_is_available(db, owner):
            raise ApplicationError("Application owner is unavailable", status_code=409)
        agent = await db.get_live_agent_configuration(agent_id, owner) if agent_id else None
        if agent is None or agent["deletion_pending"]:
            raise ApplicationError("The original build agent is missing or archived", status_code=409)
        async with self._resource_updates:
            try:
                directory = BuildDirectory(app_dir, os.stat(app_dir))
            except OSError as error:
                raise ApplicationError(f"Application directory unavailable: {app_dir}: {error}", status_code=409) from error
            await self._require_exclusive_resources(row["id"], app_dir, owner)
            if not os.path.isdir(app_dir):
                raise ApplicationError(f"Application directory missing or not a directory: {app_dir}", status_code=409)
            if not os.access(app_dir, os.R_OK | os.W_OK | os.X_OK):
                raise ApplicationError(f"Application directory is not readable and writable: {app_dir}", status_code=409)
        sid = row["session_id"]
        stored = await db.load_session_for_restore(sid) if sid else None
        if stored is not None:
            if (stored["user_id"] != owner or stored["agent_id"] != agent_id
                    or stored["app_id"] not in (None, row["id"]) or stored["origin"] != "application"):
                raise ApplicationError("Stored build session belongs to another application or agent", status_code=409)
            if os.path.realpath(stored["working_dir"]) != os.path.realpath(app_dir):
                raise ApplicationError("Stored build session working directory differs from the project", status_code=409)
        if session is not None:
            if (stored is None or stored["archived"] or session.id != sid or session.user_id != owner
                    or session.agent_id != agent_id or session.app_id not in (None, row["id"])
                    or session.origin != "application"):
                raise ApplicationError("Build session is unavailable or its binding changed", status_code=409)
            if os.path.realpath(session.working_dir) != os.path.realpath(app_dir):
                raise ApplicationError("Build session working directory differs from the project", status_code=409)
        return agent, directory

    @staticmethod
    def _build_admission(
        row: dict[str, Any], session: Session, directory: BuildDirectory, *, initialize: bool = False,
    ) -> BuildAdmission:
        return BuildAdmission(
            row["id"], row["user_id"], row["agent_id"], directory, session.working_dir,
            row["name"], row["entrypoint"], initialize,
        )

    async def request_build(
        self, app_id: str, prompt: str, user_id: str | None = None
    ) -> dict[str, Any]:
        """Serialize build admission with this application's projection writers."""
        await self.get_application(app_id, user_id)
        if not (prompt or "").strip():
            raise ApplicationError("prompt must be a non-empty string")
        failed = False
        try:
            async with self._build_updates.setdefault(app_id, asyncio.Lock()):
                return await self._admit_build(app_id, prompt, user_id)
        except (SessionAdmissionClosed, AgentConfigurationError, BuildRefused) as error:
            failed = True
            raise ApplicationError(f"The build did not start: {error}", status_code=409) from error
        except BaseException:
            failed = True
            raise
        finally:
            async def publish() -> None:
                try:
                    row = await self._require_db().get_application(
                        app_id, user_id, include_latest_build=True,
                    )
                    if row is not None:
                        await self._broadcast_application("application_updated", row)
                except Exception as cleanup_error:
                    self._require_db().health.require_healthy()
                    if failed or isinstance(cleanup_error, DatabaseBusy):
                        logger.warning(
                            "Application build cleanup notification failed app=%s error_type=%s",
                            app_id, type(cleanup_error).__name__, exc_info=True,
                        )
                        return
                    raise
            # A subscriber may request the next build. Publishing never holds
            # the application lock, including on refusal or caller cancellation.
            await complete_cleanup(publish())

    async def _admit_build(
        self, app_id: str, prompt: str, user_id: str | None,
    ) -> dict[str, Any]:
        """Iterate always maintains the registered project, with or without prior chat."""
        db = self._require_db()
        if self.session_mgr is None:
            raise ApplicationError("ApplicationManager not bound", status_code=500)
        row = await self.get_application(app_id, user_id)

        prompt = (prompt or "").strip()
        self.require_writable(row)
        if not prompt:
            raise ApplicationError("prompt must be a non-empty string")

        session_id = row["session_id"]
        session = self.session_mgr.get_session(session_id) if session_id else None
        agent, directory = await self._require_build_project(row, session)
        if session is None:
            agent_id = row["agent_id"]
            if session_id is not None:
                # A builder archived before attribution was retained still has
                # this exact relationship; save it before repointing the app.
                await db.retain_application_session_owner(session_id)
            session = await self.session_mgr.create_session(
                agent_id=agent_id,
                name=f"Build: {row['name']}",
                working_dir=row["app_dir"],
                origin="application",
                app_id=app_id,
                backend=(agent.get("backend") or "claude-code"),
            )
            await self._require_build_project({**row, "session_id": session.id}, session)
            directory.require_current(session.working_dir)
            await db.update_application(app_id, session_id=session.id)
        body = self.compose_change_prompt(row, prompt)

        async def admit() -> None:
            try:
                assert self.session_mgr is not None
                receipt = await self.session_mgr.start_message(
                    session.id, body, source="application", build=self._build_admission(row, session, directory),
                )
            except ValueError as exc:
                raise ApplicationError(f"The build did not start: {exc}", status_code=409) from exc
            if not receipt.accepted:
                raise ApplicationError("Session admission is closed; the build did not start", status_code=409)

        # Owner admission does not await its publisher or completion consumers.
        await complete_cleanup(admit())
        return await self.get_application(app_id, user_id, include_latest_build=True)

    # ----------------------------------------------------------------- update

    async def update_application(
        self, app_id: str, user_id: str | None = None, **fields: Any
    ) -> dict[str, Any]:
        row = await self.get_application(app_id, user_id)

        async def update() -> dict[str, Any]:
            return await self._update_application(app_id, **fields)

        updated = await self.run_effect(app_id, row["user_id"], update, entry_correction=fields.keys() == {"entrypoint"})
        await self._broadcast_application("application_updated", updated)
        return updated

    async def _update_application(self, app_id: str, **fields: Any) -> dict[str, Any]:
        """Rename / re-icon / repoint the entrypoint. The directory never
        moves — `app_dir` is the identity of the files on disk."""
        db = self._require_db()
        row = await self.get_application(app_id, include_latest_build=True)
        updates: dict[str, Any] = {}

        if "name" in fields and fields["name"] is not None:
            new_name = str(fields["name"]).strip()
            if not new_name:
                raise ApplicationError("Application name cannot be empty")
            updates["name"] = new_name
        if "description" in fields and fields["description"] is not None:
            updates["description"] = str(fields["description"]).strip()
        if "icon" in fields:
            updates["icon"] = fields["icon"]
        if "entrypoint" in fields and fields["entrypoint"] is not None:
            ep = str(fields["entrypoint"]).strip()
            if not is_safe_relative_path(ep) or resolve_static_path(row["app_dir"], ep) is None:
                raise ApplicationError("entrypoint must be a path inside the app")
            updates["entrypoint"] = ep

        if not updates:
            assert row is not None  # just written above
            return row
        updates["updated_at"] = _now()
        try:
            await db.update_application(app_id, **updates)
        except ApplicationNameConflict as error:
            raise ApplicationError(
                f"An application named {updates['name']!r} already exists", status_code=409,
            ) from error
        # An entrypoint change can flip a failed app to ready (and back), so
        # re-derive rather than trusting the stored status.
        if "entrypoint" in updates and app_id not in db.blocked_app_writers:
            await self._evaluate({**row, **updates})
        updated = await db.get_application(app_id, include_latest_build=True)
        assert updated is not None  # written immediately above
        return updated

    # ---------------------------------------------------- archive and sidebar pins

    async def set_archived(
        self, app_id: str, archived: bool, user_id: str | None = None
    ) -> dict[str, Any]:
        """Keep the archived App's files and restore it to the sidebar."""
        return await self._set_visibility(app_id, user_id, field="archived", value=archived)

    async def set_pinned(
        self, app_id: str, pinned: bool, user_id: str | None = None
    ) -> dict[str, Any]:
        """Change the sidebar shortcut while leaving the App available."""
        return await self._set_visibility(app_id, user_id, field="pinned", value=pinned)

    async def _set_visibility(
        self, app_id: str, user_id: str | None, *, field: ApplicationVisibilityField, value: bool,
    ) -> dict[str, Any]:
        db = self._require_db()
        if user_id is None:
            user_id = (await self.get_application(app_id))["user_id"]

        async def commit() -> tuple[dict[str, Any], bool]:
            if app_id in db.blocked_app_writers:
                await self.get_application(app_id, user_id)
                self.require_writer_exit(app_id)
            try:
                result = await db.set_application_visibility(app_id, user_id, field=field, value=value, updated_at=_now())
            except ApplicationNameConflict as error:
                raise ApplicationError(
                    "An active application already uses this name. Rename this application before restoring it.",
                    status_code=409,
                ) from error
            if result == "missing":
                raise ApplicationError("Application not found", status_code=404)
            if result == "deleting":
                raise ApplicationError("Application deletion is unfinished; retry deletion", status_code=409)
            if result == "owner_unavailable":
                raise ApplicationError("Application owner is unavailable", status_code=403)
            if result == "archived":
                raise ApplicationError("Restore the application before pinning it")
            return result

        async def publish(result: tuple[dict[str, Any], bool]) -> None:
            row, changed = result
            if changed:
                kind = "application_archived" if field == "archived" and value else "application_updated"
                await self._broadcast_application(kind, row)

        updated, _ = await self.run_effect(app_id, user_id, commit, after_commit=publish)
        return updated

    async def reorder_pins(
        self, ordered_ids: list[str], user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Set the sidebar order of the pinned applications; returns every
        live application. Every id must name a pinned, live one, once — and
        one of this account's, so an id from another account is "not a pinned
        application" rather than a row this reorders."""
        db = self._require_db()
        if len(set(ordered_ids)) != len(ordered_ids):
            raise ApplicationError("An application appears twice in the order")
        try:
            after, changed = await db.reorder_application_pins(ordered_ids, user_id=user_id)
        except ValueError as exc:
            raise ApplicationError(str(exc)) from exc
        for row in changed:
            await self._broadcast_application("application_updated", row)
        return after

    # ----------------------------------------------------------------- delete

    async def delete_application(
        self, app_id: str, *, keep_files: bool = False, user_id: str | None = None
    ) -> None:
        """Take cleanup ownership; cancellation only ends this HTTP wait."""
        async with self._build_updates.setdefault(app_id, asyncio.Lock()):
            row = await self.get_application(app_id, user_id)
            self.require_writer_exit(app_id)
            state = row.get("deletion")
            if state is not None and state["keep_files"] != keep_files:
                raise ApplicationError("Deletion already owns a different keep_files choice", status_code=409)
            active = self._deletions.get(app_id)
            if active is not None and not active[1].done() and active[0] != keep_files:
                raise ApplicationError("Deletion already owns a different keep_files choice", status_code=409)
            if active is None or active[1].done():
                state = state or {"phase": "retiring", "keep_files": keep_files, "error": None}
                # The operation owns this write too: an abandoned HTTP wait
                # cannot strand an acknowledged phase without its executor.
                task = asyncio.create_task(self._delete_owned(row, state), name=f"delete-application-{app_id}")
                self._deletions[app_id] = (keep_files, task)
                if self.session_mgr is not None:
                    self.session_mgr._own_task(task)
            else:
                task = active[1]
        await asyncio.shield(task)

    async def _delete_owned(self, row: dict[str, Any], state: dict[str, Any]) -> None:
        from .app_agent import app_agent_manager
        from .app_backends import backend_supervisor

        db = self._require_db()
        app_id = row["id"]
        state = dict(state, error=None)
        async with self._build_updates.setdefault(app_id, asyncio.Lock()):
            await db.set_application_deletion(app_id, state)
            backend_supervisor.close_application(app_id)
            handoff = self._pending_handoffs.pop(app_id, None)
            self._write_waiters.pop(app_id, None)
        if handoff is not None and handoff.reopening is not None:
            # Deletion revoked reopen authority. Join even a cancelled scan
            # before a later phase can fail and hand deletion to a retry.
            await asyncio.wait({handoff.reopening})
        session_ids = await db.application_session_ids(app_id)
        try:
            # A preexisting conflict must not advance the original phase or
            # retire writers. Recheck below after those writers have exited.
            async with self._resource_updates:
                await self._require_exclusive_resources(
                    app_id, row["app_dir"], row.get("user_id"), require_managed=not state["keep_files"], removing=not state["keep_files"],
                )
            if state["phase"] == "retiring":
                if self.session_mgr is None:
                    raise ApplicationError("ApplicationManager not bound", status_code=500)
                # Close the original Sessions before independent-work drain;
                # no stopped BG/delegation return can wake a new execution.
                await self.session_mgr.retire_application_writers(session_ids)
            if await application_git_pending(db, app_id, session_ids):
                raise ApplicationError("An application session is waiting for Git execution retirement", status_code=409)
            # A later account task in a completed delegation is independent
            # of that round's cancellation, but still owns this App's files.
            # The lease covers both startup and execution until retirement.
            while (lease := self._write_leases.get(app_id)) is not None:
                if not lease.releasing:
                    raise ApplicationError("Application deletion is waiting for an active writer to exit", status_code=409)
                await lease.released.wait()
            if state["phase"] == "retiring":
                await backend_supervisor.stop(app_id)
                if app_agent_manager.session_mgr is self.session_mgr:
                    await app_agent_manager.delete_conversations_for_app(app_id)
                state = dict(state, phase="files")
                await db.set_application_deletion(app_id, state)
            async with self._resource_updates:
                removals = await self._require_exclusive_resources(
                    app_id, row["app_dir"], row.get("user_id"), require_managed=not state["keep_files"], removing=not state["keep_files"],
                )
                if not state["keep_files"]:
                    for target, is_link in removals:
                        if is_link:
                            await asyncio.to_thread(target.unlink, missing_ok=True)
                            continue
                        path = str(target)
                        try:
                            await asyncio.to_thread(shutil.rmtree, path)
                        except FileNotFoundError:
                            # Only an absent target is complete; a missing child
                            # inside a still-present directory remains an error.
                            if os.path.lexists(path):
                                raise
                _, rewind_updates = await db.delete_application(app_id, release_rewind_worktree=not state["keep_files"])
        except Exception as exc:
            db.health.require_healthy()
            state = dict(state, error=str(exc))
            await db.set_application_deletion(app_id, state)
            await self._broadcast_application(
                "application_updated", await db.get_application(app_id, include_latest_build=True),
            )
            if isinstance(exc, ApplicationError):
                raise
            raise ApplicationError(f"Application deletion unfinished: {exc}", status_code=409) from exc
        # Only confirmed deletion releases the temporary prohibition. History
        # remains usable; a future human input may recreate its working dir.
        if self.session_mgr is not None:
            await self.session_mgr.release_application_writers(
                session_ids, rewind_updates=rewind_updates,
            )
        self._deletions.pop(app_id, None)
        await self._broadcast_application("application_deleted", row)

    def _check_retired_entry(self, row: dict[str, Any]) -> ApplicationEntryCheck:
        built = self.is_built(row)
        icon_src: str | None = row.get("icon_src")
        try:
            icon_src = discover_icon_src(row["app_dir"], row["entrypoint"])
        except Exception:
            logger.exception("icon discovery failed during session retirement app=%s", row["id"])
        return ApplicationEntryCheck(
            app_id=row["id"],
            user_id=row["user_id"],
            session_id=row["session_id"],
            app_dir=row["app_dir"],
            entrypoint=row["entrypoint"],
            built=built,
            icon_src=icon_src,
            updated_at=_now(),
        )

    async def archive_retired_builder(
        self, session_id: str, app_id: str, user_id: str, ended_inputs: tuple[str, ...], generation: str,
        *, archive_check: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        """A lost admission receipt leaves no completion callback to reopen the App."""
        db = self._require_db()
        async with self._build_updates.setdefault(app_id, asyncio.Lock()):
            for _ in range(4):
                row = await db.get_application(app_id, user_id)
                check = None
                if (row and row["session_id"] == session_id and row["status"] == STATUS_BUILDING
                        and row["deletion"] is None):
                    check = self._check_retired_entry(row)
                try:
                    return await db.archive_retired_builder(
                        session_id, app_id, ended_inputs, generation, check=check, archive_check=archive_check,
                    )
                except ApplicationEntryChanged:
                    continue
        raise ApplicationError("Application changed repeatedly during builder archive", status_code=409)

    async def delete_bound_session(
        self,
        session_id: str,
        user_id: str,
        *,
        writers_retired: bool,
        seal_factory: Callable[[], AbstractAsyncContextManager[Any]],
    ) -> tuple[bool, list[dict[str, Any]]]:
        """Delete a retired session and atomically unbind any owned applications."""
        db = self._require_db()
        for _ in range(4):
            initial = sorted(
                (r for r in await db.get_applications_for_session(session_id) if r["user_id"] == user_id),
                key=lambda r: r["id"],
            )
            locked_ids = [r["id"] for r in initial]
            async with AsyncExitStack() as stack:
                for app_id in locked_ids:
                    await stack.enter_async_context(self._build_updates.setdefault(app_id, asyncio.Lock()))
                current = sorted(
                    (r for r in await db.get_applications_for_session(session_id) if r["user_id"] == user_id),
                    key=lambda r: r["id"],
                )
                if any(r["id"] not in locked_ids for r in current):
                    continue
                specs: dict[str, ApplicationEntryCheck] = {}
                if writers_retired:
                    for row in current:
                        if row.get("deletion") is not None or row["status"] != STATUS_BUILDING:
                            continue
                        specs[row["id"]] = self._check_retired_entry(row)
                try:
                    async with seal_factory():
                        return await db.delete_session_and_unbind_applications(
                            session_id,
                            user_id=user_id,
                            writers_retired=writers_retired,
                            unbind_specs=specs,
                        )
                except ApplicationEntryChanged:
                    continue
        raise ApplicationError("Bound applications changed repeatedly while deleting this session", status_code=409)

    # ---------------------------------------------------- write admission

    async def resolve_writable_app_id(self, session: Session) -> str | None:
        """Resolve the persistent App owning writes from this session, or None.

        Running app-agent conversations (`origin == "app"`) never pause or
        serialize with the application's backend.
        """
        app_id = await self.queue_app_id(session)
        if self.db is None or app_id is None:
            return None
        # Histories retain the old ID after successful App deletion.
        row = await self.db.get_application(app_id, session.user_id)
        return app_id if row is not None and row["user_id"] == session.user_id else None

    async def queue_app_id(self, session: Session) -> str | None:
        """Identify a queue's App relationship, not permission to execute."""
        if self.db is None or session.origin not in {"application", "fork", "delegation"}:
            return None
        source_id, origin, app_id = session.id, session.origin, session.app_id
        parent_id = session.parent_session_id
        seen = {source_id}
        while origin == "delegation":
            if not parent_id or parent_id in seen or len(seen) > 32:
                break
            source_id = parent_id
            seen.add(source_id)
            parent = self.session_mgr.get_session(source_id, session.user_id) if self.session_mgr else None
            if parent is not None:
                origin, app_id, parent_id = parent.origin, parent.app_id, parent.parent_session_id
            else:
                # Ownership remains visible even when deletion blocks restore.
                rows = await self.db.load_sessions(
                    session_id=source_id, user_id=session.user_id, include_archived=True,
                )
                if not rows or rows[0]["user_id"] != session.user_id:
                    break
                stored = rows[0]
                origin, app_id, parent_id = stored["origin"], stored["app_id"], stored["parent_session_id"]
        if origin == "delegation" or (origin == "fork" and app_id):
            # Shared Rewinds and detached delegates retain the App but can
            # descend from a data chat. Only code writers pause the backend.
            # A live delegate can predate the transaction deleting its parent.
            retained = app_id if origin == "fork" else await self.db.writer_app_id(session.id)
            if retained is None:
                return None
            app = await self.db.get_application(retained, session.user_id)
            if not app or app["user_id"] != session.user_id:
                return None
            async with self.db.transaction(write=False) as tx:
                if await writer_role(tx, session.id, retained) == "data":
                    return None
            return retained
        if origin not in {"application", "fork"}:
            return None
        if app_id:
            return app_id
        # A legacy builder may still be identified by its current binding.
        bound = await self.db.get_applications_for_session(source_id)
        return next((row["id"] for row in bound if row["user_id"] == session.user_id), None)

    @contextmanager
    def track_write_admission(self, app_id: str, session: Session, request_id: str) -> Iterator[None]:
        """Keep an existing pause through SQLite commit and Owner queue publication.

        Admission itself never claims a turn or stops a backend. The pause
        may change hands before SQLite returns, so track the original input
        independently of the current lease.
        """
        ref = RequestRef(session.id, request_id, session.user_id)
        pending = self._write_admissions.setdefault(app_id, {})
        pending[ref] = session
        try:
            yield
        finally:
            del pending[ref]
            if not pending:
                del self._write_admissions[app_id]
            handoff = self._pending_handoffs.get(app_id)
            pause = self._write_leases.get(app_id) or handoff
            if pause is not None and pause.user_id == session.user_id and session._pending_queue:
                pause.sessions[session.id] = session
            if handoff is not None:
                # Refusal, rollback or a non-dispatchable queue can leave
                # the original pause without a successor.
                self._reopen_if_unclaimed(handoff)

    def _next_writer(self, session: Session) -> str | None:
        manager = self.session_mgr
        if (manager is None or manager.get_session(session.id) is not session
                or manager._admission_closed or manager.session_deleting(session.id)
                or session._forking or session._archive_reservation is not None):
            return None
        eligible = manager._eligible_request(session)
        if eligible is None:
            return None
        pending = session._pending_queue[eligible]
        owner = manager._session_owners.get(id(session))
        if owner is not None and (owner.failed or owner.input_claim_blocked(pending)):
            return None
        return pending.request_id if pending.operation == "message" else None

    def _prune_write_waiters(self, app_id: str) -> list[_AppWriteWaiter]:
        waiters = self._write_waiters.get(app_id)
        if not waiters:
            self._write_waiters.pop(app_id, None)
            return []
        alive = [w for w in waiters if self._next_writer(w.session) == w.request_id]
        if alive:
            self._write_waiters[app_id] = alive
        else:
            self._write_waiters.pop(app_id, None)
        return alive

    def _enqueue_write_waiter(
        self, app_id: str, session: Session, request_id: str, work_id: str | None,
    ) -> None:
        waiters = self._write_waiters.setdefault(app_id, [])
        if not any(w.session_id == session.id and w.request_id == request_id for w in waiters):
            waiters.append(_AppWriteWaiter(app_id, session.id, request_id, work_id, session))

    def _remove_write_waiter(self, app_id: str, session_id: str, request_id: str) -> None:
        waiters = self._write_waiters.get(app_id)
        if not waiters:
            return
        remaining = [w for w in waiters if not (w.session_id == session_id and w.request_id == request_id)]
        if remaining:
            self._write_waiters[app_id] = remaining
        else:
            self._write_waiters.pop(app_id, None)

    def _waiting_writers(self, pause: _AppWriteLease | _PendingBackendHandoff) -> dict[str, Session]:
        # A registered request can be withdrawn while its replacement is
        # still loading. Keep the actual successor sessions for that check.
        writers = {w.session_id: w.session for w in self._prune_write_waiters(pause.app_id)}
        for session in pause.sessions.values():
            if self._next_writer(session) is not None:
                writers[session.id] = session
        for ref, session in self._write_admissions.get(pause.app_id, {}).items():
            if ref.user_id == pause.user_id:
                writers[ref.session_id] = session
        return writers

    def _wake_app_waiters(self, app_id: str) -> None:
        if self.session_mgr is None:
            return
        waiters = self._prune_write_waiters(app_id)
        for waiter in waiters:
            owner = self.session_mgr._session_owners.get(id(waiter.session))
            if owner is not None:
                owner.wake()

    def try_claim_write_turn(
        self, app_id: str, session: Session, request_id: str, work_id: str | None,
    ) -> _AppWriteHolder | None:
        """Synchronously claim or inherit the write lease for `app_id`.

        Does not pause or touch the backend; backend pause happens only after
        `claim_input` succeeds so pre-schedule withdrawals never stop a server.
        """
        from .delegations import delegation_manager

        active = self._write_leases.get(app_id)
        if active is not None:
            if (not active.releasing and work_id is not None and active.caller is not None
                    and delegation_manager.db is self.db
                    and delegation_manager.is_descendant_work(work_id, active.root_work_id, active.caller)):
                self._remove_write_waiter(app_id, session.id, request_id)
                holder = _AppWriteHolder(active, session.id, request_id, work_id, is_root=False)
                active.holders.add(holder)
                active.sessions[session.id] = session
                return holder
            self._enqueue_write_waiter(app_id, session, request_id, work_id)
            return None

        waiters = self._prune_write_waiters(app_id)
        if waiters and (waiters[0].session_id, waiters[0].request_id) != (session.id, request_id):
            self._enqueue_write_waiter(app_id, session, request_id, work_id)
            return None
        self._remove_write_waiter(app_id, session.id, request_id)
        return self._claim_root_writer(
            app_id, session, request_id, work_id, caller=RequestRef(session.id, request_id, session.user_id),
        )

    def _claim_root_writer(
        self, app_id: str, session: Session, request_id: str, work_id: str | None, *, caller: RequestRef | None,
    ) -> _AppWriteHolder:
        handoff = self._pending_handoffs.pop(app_id, None)
        lease = _AppWriteLease(
            app_id=app_id, app_dir="", user_id=session.user_id, root_work_id=work_id, caller=caller,
        )
        if handoff is not None:
            lease.app_dir = handoff.app_dir
            lease.sessions = handoff.sessions
            lease.pause_token = handoff.pause_token
            lease.dep_fingerprint = handoff.dep_fingerprint
            lease.paused = True
        lease.sessions[session.id] = session
        holder = _AppWriteHolder(lease, session.id, request_id, work_id, is_root=True)
        lease.holders.add(holder)
        self._write_leases[app_id] = lease
        return holder

    async def admit_background_write(self, session: Session, caller: RequestRef) -> None:
        """An account launch must start now or refuse without queuing a turn."""
        app_id = await self.resolve_writable_app_id(session)
        if app_id is None:
            return
        if app_id in self._write_leases or app_id in self._pending_handoffs or self._prune_write_waiters(app_id):
            raise ApplicationError("Another write is currently active for this application", status_code=409)
        holder = self.try_claim_write_turn(app_id, session, caller.request_id, None)
        assert holder is not None
        try:
            await self.prepare_write_lease(holder)
        finally:
            # The original BG reservation already owns this caller. Its
            # retirement notification covers failed starts as well as exit.
            await self.release_write_holder(holder)

    async def prepare_write_lease(self, holder: _AppWriteHolder) -> None:
        """Pause after the original input claim or independent BG reservation."""
        lease = holder.lease
        row = await self.get_application(lease.app_id, lease.user_id)
        self.require_writable(row)
        await self._pause_writer(lease, row["app_dir"])

    async def _pause_writer(self, lease: _AppWriteLease, app_dir: str) -> None:
        from .app_backends import backend_supervisor

        if lease.paused:
            if lease.app_dir != app_dir:
                raise ApplicationError("Application directory changed during backend handoff", status_code=409)
        else:
            lease.app_dir = app_dir
            token = await backend_supervisor.pause_for_build(lease.app_id, app_dir)
            try:
                lease.dep_fingerprint = await _scan_dependencies(app_dir)
            except BaseException:
                backend_supervisor.reopen_after_build(
                    lease.app_id, app_dir, token=token, invalidate_install=True,
                )
                raise
            lease.pause_token = token
            lease.paused = True
        if not backend_supervisor.owns_build_pause(lease.app_id, lease.pause_token):
            raise ApplicationError("Application deletion superseded the write pause", status_code=409)

    async def acquire_rewind_write_lease(
        self, app_id: str, working_dir: str, session: Session,
    ) -> _AppWriteHolder:
        """Acquire an exclusive write lease before a file-reverting rewind."""
        row = await self.get_application(app_id, session.user_id)
        self.require_writable(row)
        # Git reserves the physical directory. The supervisor keys its
        # installation by the registered address, which may be a symlink.
        app_dir = row["app_dir"]
        try:
            directory = BuildDirectory(app_dir, os.stat(app_dir))
            directory.require_current(working_dir)
        except (OSError, BuildRefused) as error:
            raise ApplicationError(str(error), status_code=409) from error
        if app_id in self._write_leases:
            raise ApplicationError(
                "Another write is currently active for this application", status_code=409,
            )
        holder = self._claim_root_writer(app_id, session, f"rewind-{uuid.uuid4().hex}", None, caller=None)
        holder.rewind_directory = directory
        try:
            await self._pause_writer(holder.lease, app_dir)
            try:
                directory.require_current(working_dir)
            except BuildRefused as error:
                holder.lease.dep_fingerprint = None
                raise ApplicationError(str(error), status_code=409) from error
        except BaseException:
            await self.release_write_holder(holder)
            raise
        return holder

    def _has_active_child_work(self, lease: _AppWriteLease) -> bool:
        if lease.caller is None:
            return False
        from .bg_tasks import bg_task_manager
        from .delegations import delegation_manager

        work_ids = {lease.root_work_id} if lease.root_work_id else set()
        if delegation_manager.db is self.db:
            child_ids, writing = delegation_manager.writer_descendants(lease.root_work_id, lease.caller)
            if writing:
                return True
            work_ids.update(child_ids)
        return bg_task_manager._db is self.db and bg_task_manager.has_active_writers(work_ids, lease.caller)

    def _on_work_retired(self, _work_id: str | None) -> None:
        if self.db is None:
            return

        for lease in tuple(self._write_leases.values()):
            if lease.releasing or lease.holders or lease.caller is None:
                continue
            if self._has_active_child_work(lease):
                continue
            lease.releasing = True
            task = asyncio.create_task(
                self._finish_lease_release(lease), name=f"app-write-release-{lease.app_id}",
            )
            if self.session_mgr is not None:
                self.session_mgr._own_task(task)

    async def release_write_holder(self, holder: _AppWriteHolder | None) -> None:
        """Release one execution holder; finalize pause/reopen only when all work exits."""
        if holder is None or holder.released:
            return
        holder.released = True
        lease = holder.lease
        lease.holders.discard(holder)
        if self._write_leases.get(lease.app_id) is not lease or lease.releasing:
            return
        if lease.holders or self._has_active_child_work(lease):
            return
        lease.releasing = True
        await self._finish_lease_release(lease)

    async def _finish_lease_release(self, lease: _AppWriteLease) -> None:
        try:
            if lease.paused:
                await self._finish_pause(lease)
        finally:
            self._retire_write_lease(lease)

    def _retire_write_lease(self, lease: _AppWriteLease) -> None:
        if self._write_leases.get(lease.app_id) is lease:
            del self._write_leases[lease.app_id]
        if lease.paused:
            # Even a writer that handed the pause to a successor may have
            # changed the entrypoint during an outstanding projection.
            self._entry_observations.discard(lease.app_id)
        lease.released.set()
        self._wake_app_waiters(lease.app_id)

    def cancel_write_waiter_for_session(
        self, session_id: str, *, request_id: str | None = None, session: Session | None = None,
    ) -> None:
        """Drop cancelled/withdrawn waiters and release any orphaned backend handoff."""
        affected = set()
        for app_id in list(self._write_waiters):
            waiters = self._write_waiters.get(app_id)
            if not waiters:
                continue
            remaining = [
                w for w in waiters
                if not (w.session_id == session_id and (request_id is None or w.request_id == request_id))
            ]
            if len(remaining) == len(waiters):
                continue
            affected.add(app_id)
            if remaining:
                self._write_waiters[app_id] = remaining
            else:
                self._write_waiters.pop(app_id, None)
            self._wake_app_waiters(app_id)
        for app_id, handoff in list(self._pending_handoffs.items()):
            if app_id not in affected and session_id not in handoff.sessions:
                continue
            if session is None or (request_id is None and self._next_writer(session) is not None):
                # Failed Owner or an explicit refusal despite a queued input
                # (e.g. quota). That input cannot keep the proxy sealed.
                handoff.sessions.pop(session_id, None)
            self._reopen_if_unclaimed(handoff)

    def _reopen_if_unclaimed(self, handoff: _PendingBackendHandoff) -> None:
        if handoff.reopening or self._waiting_writers(handoff):
            return
        task = asyncio.create_task(
            self._finish_pause(handoff), name=f"app-handoff-reopen-{handoff.app_id}",
        )
        handoff.reopening = task
        if self.session_mgr is not None:
            self.session_mgr._own_task(task)

    async def _run_entry_recheck(self, app_id: str) -> None:
        try:
            await self._await_projection_store(self.recheck_application_entry, app_id)
        except DatabaseLockAdmissionClosed:
            pass
        except Exception:
            logger.exception("Independent entrypoint recheck failed app=%s", app_id)

    def _schedule_entry_recheck(self, app_id: str) -> None:
        self._entry_observations.discard(app_id)
        # Never await _build_updates[app_id] on the SessionOwner task:
        # request_build holds _build_updates while submitting to SessionOwner.
        task = asyncio.create_task(
            self._run_entry_recheck(app_id), name=f"app-entry-recheck-{app_id}",
        )
        if self.session_mgr is not None:
            self.session_mgr._own_task(task)

    def _owns_pause(self, pause: _AppWriteLease | _PendingBackendHandoff) -> bool:
        from .app_backends import backend_supervisor

        # A successor may inherit the very same token. Deletion replaces
        # the temporary pause with a permanent seal.
        if isinstance(pause, _PendingBackendHandoff) and self._pending_handoffs.get(pause.app_id) is not pause:
            return False
        return backend_supervisor.owns_build_pause(pause.app_id, pause.pause_token)

    async def _finish_pause(self, pause: _AppWriteLease | _PendingBackendHandoff) -> None:
        if not self._owns_pause(pause):
            return
        successors = self._waiting_writers(pause)
        if successors:
            self._handoff_pause(pause, successors)
            return
        after_fp = None
        try:
            after_fp = await _scan_dependencies(pause.app_dir)
        except Exception:
            logger.exception("Dependency scan unavailable app=%s", pause.app_id)
        finally:
            # The thread only reads. Even repeated cancellation cannot interrupt
            # the ownership check and handoff, and a late result has no effects.
            self._settle_pause(pause, after_fp)

    def _settle_pause(self, pause: _AppWriteLease | _PendingBackendHandoff, after_fp: _DepFingerprint) -> None:
        from .app_backends import backend_supervisor

        app_id = pause.app_id
        if not self._owns_pause(pause):
            return
        successors = self._waiting_writers(pause)
        if successors:
            if after_fp is None:
                pause.dep_fingerprint = None
            self._handoff_pause(pause, successors)
            return
        if isinstance(pause, _PendingBackendHandoff):
            del self._pending_handoffs[app_id]
        backend_supervisor.reopen_after_build(
            app_id, pause.app_dir, token=pause.pause_token,
            invalidate_install=after_fp is None or pause.dep_fingerprint != after_fp,
        )
        self._schedule_entry_recheck(app_id)

    def _handoff_pause(
        self, pause: _AppWriteLease | _PendingBackendHandoff, successors: dict[str, Session],
    ) -> None:
        pause.sessions.update(successors)
        if isinstance(pause, _PendingBackendHandoff):
            pause.reopening = None
            return
        self._pending_handoffs[pause.app_id] = _PendingBackendHandoff(
            app_id=pause.app_id, app_dir=pause.app_dir, user_id=pause.user_id,
            pause_token=pause.pause_token, dep_fingerprint=pause.dep_fingerprint, sessions=pause.sessions,
        )
        if self.session_mgr is not None:
            for session in successors.values():
                owner = self.session_mgr._session_owners.get(id(session))
                if owner is not None:
                    owner.wake()

    async def recheck_application_entry(self, app_id: str) -> dict[str, Any] | None:
        """Independently recheck entrypoint/icon without touching build outcome metadata."""
        if self.db is None:
            return None
        db = self.db
        admission = self.session_mgr.completion_storage_admission if self.session_mgr else None
        async with self._build_updates.setdefault(app_id, asyncio.Lock()):
            row = await db.get_application(app_id, lock_admission=admission)
            if row is None or row.get("deletion") is not None or row["status"] == STATUS_BUILDING:
                return None
            built = self.is_built(row)
            if _is_preparation_failure(row):
                new_status = row["status"]
                new_error = row["error"]
            elif built:
                new_status = STATUS_READY
                new_error = None
            else:
                new_status = STATUS_FAILED
                new_error = row["error"] if row["status"] == STATUS_FAILED and row.get("error") else (
                    f"{row['entrypoint']} is unavailable."
                )
            icon_src = row.get("icon_src")
            try:
                icon_src = discover_icon_src(row["app_dir"], row["entrypoint"])
            except Exception:
                logger.exception("icon discovery failed during entry recheck app=%s", app_id)
            fields = {
                "status": new_status,
                "error": new_error,
                "icon_src": icon_src,
                "updated_at": _now(),
            }

            def require_current_entry() -> None:
                # A shared writer need not change the bound App row. If it
                # entered or already finished, its own recheck owns the result.
                lease = self._write_leases.get(app_id)
                if (app_id not in self._entry_observations or (lease is not None and lease.paused)
                        or app_id in self._pending_handoffs or self.is_built(row) != built):
                    raise ApplicationEntryChanged()

            self._entry_observations.add(app_id)
            try:
                updated = await db.recheck_application_entry(
                    row, fields, before_commit=require_current_entry, lock_admission=admission,
                )
            except ApplicationEntryChanged:
                return None
            finally:
                self._entry_observations.discard(app_id)
        if updated is not None:
            await self._broadcast_application("application_updated", updated)
        return updated

    # ------------------------------------------------------------- build eval

    def is_built(self, row: dict[str, Any]) -> bool:
        return entry_available(row["app_dir"], row["entrypoint"])

    def presentation(self, row: dict[str, Any]) -> dict[str, Any]:
        """Recheck cached sources for both HTTP and broadcasts without changing the stored outcome."""
        row = {**row, "writer_exit_unconfirmed": bool(self.db and row["id"] in self.db.blocked_app_writers)}
        if "latest_build" not in row or row["latest_build"] is None:
            row = {**row, "latest_build": {"state": "unknown", "request_id": None, "error": None}}
        if not row["writer_exit_unconfirmed"] and row["status"] == STATUS_READY and row.get("deletion") is None and not self.is_built(row):
            row = {**row, "status": STATUS_FAILED, "error": row["error"] or f"{row['entrypoint']} is unavailable."}
        if icon := row.get("icon_src"):
            # Inline data bypasses the static route. A replacement page at
            # the same address must declare the cached value itself.
            if icon.lower().startswith("data:"):
                visible = entry_icon_src(row["app_dir"], row["entrypoint"]) == icon
            else:
                visible = resolve_static_path(row["app_dir"], icon) is not None
            if not visible:
                row = {**row, "icon_src": None}
        return row

    async def _evaluate(
        self, row: dict[str, Any], *,
        completion: RequestCompletion | None = None,
        before_commit: Callable[[], None] | None = None,
        lock_admission: DatabaseLockAdmission | None = None,
    ) -> dict[str, Any] | None:
        """Report entrypoint availability separately from the original request's outcome."""
        db = self._require_db()
        app_id = row["id"]

        built = self.is_built(row)
        if built:
            fields = {
                "status": STATUS_READY,
                "error": None,
            }
        else:
            fields = {
                "status": STATUS_FAILED,
                "error": f"{row['entrypoint']} is unavailable.",
            }
        # Re-discover the app's own icon on every evaluation, including a
        # failed one: an agent can write a perfectly good logo in a build that
        # also errored, and an icon deleted since the last build must clear
        # rather than linger. Never touches `icon` — a user's typed emoji is
        # theirs and always wins in the UI.
        try:
            fields["icon_src"] = discover_icon_src(row["app_dir"], row["entrypoint"])
        except Exception:
            logger.exception("icon discovery failed for application %s", app_id)

        fields["updated_at"] = _now()
        projection = await db.project_application_terminal(
            row, fields, completion=completion, before_commit=before_commit, lock_admission=lock_admission,
        )
        if projection is None:
            return None
        updated, _confirmed = projection
        return updated

    async def _on_broadcast(self, msg: dict[str, Any]) -> None:
        """Publish committed admission; delayed progress never writes state."""
        sid = msg.get("session_id")
        if not sid or self.db is None or self.session_mgr is None or msg.get("_dispatch_observation"):
            return
        if msg.get("type") not in {"queued", "dispatch_state"} and not (
                msg.get("type") == "status" and msg.get("status") == "running" and msg.get("operation") == "message"):
            return
        if msg.get("type") in {"queued", "dispatch_state"}:
            dispatch = msg.get("dispatch_state") or {}
            if dispatch.get("active_operation") != "message" and not any(
                    item.get("operation") == "message" for item in dispatch.get("items", [])):
                return  # Empty dispatch changes do not announce a new build.
        try:
            rows = await self.db.get_applications_for_session(
                sid, lock_admission=self.session_mgr.completion_storage_admission,
                include_latest_build=True,
            )
        except DatabaseLockAdmissionClosed:
            return
        for candidate in rows:
            if candidate.get("deletion") is None and candidate["session_id"] == sid and candidate["status"] == STATUS_BUILDING:
                await self._broadcast_application("application_updated", candidate)

    @staticmethod
    async def _await_projection_store[T, **P](
        operation: Callable[P, Awaitable[T]], *args: P.args, **kwargs: P.kwargs,
    ) -> T:
        # The existing completion observer retains the work across healthy
        # lock contention. Every attempt has its own storage deadline.
        while True:
            try:
                return await operation(*args, **kwargs)
            except (DatabaseBusy, DatabaseAdmissionExpired):
                await asyncio.sleep(0.05)

    async def _project_completion(
        self, app_id: str, session_id: str, completion: RequestCompletion,
        lock_admission: DatabaseLockAdmission,
    ) -> dict[str, Any] | None:
        db = self._require_db()
        assert self.session_mgr is not None
        # A queued input may receive its failure callback before the same
        # Owner's active writer retires. Wait outside admission, then reread.
        retirement = self.session_mgr.active_request_retirement(session_id, completion.request_id)
        if retirement is not None:
            await asyncio.shield(retirement)

        def require_retired() -> None:
            if (app_id in db.blocked_app_writers or app_id in self._write_leases
                    or app_id not in self._entry_observations):
                raise ApplicationEntryChanged()

        while app_id not in db.blocked_app_writers:
            async with self._build_updates.setdefault(app_id, asyncio.Lock()):
                row = await db.get_application(app_id, include_latest_build=True, lock_admission=lock_admission)
                if (row is None or row["session_id"] != session_id or row["deletion"] is not None
                        or row["status"] != STATUS_BUILDING):
                    return None
                latest = row["latest_build"]["request_id"]
                if not latest:
                    return None
                retirement = self.session_mgr.active_request_retirement(session_id, latest)
                if retirement is not None:
                    if not retirement.done():
                        # The original root still owns its upcoming projection.
                        return None
                    retirement.result()
                # Only a responsible observer waits for other writers. A
                # withdrawn steer must not join the root's pending cleanup.
                lease = self._write_leases.get(app_id)
                if lease is None:
                    self._entry_observations.add(app_id)
                    try:
                        require_retired()
                        return await self._evaluate(
                            row, completion=completion, before_commit=require_retired, lock_admission=lock_admission,
                        )
                    except ApplicationEntryChanged:
                        continue
                    finally:
                        self._entry_observations.discard(app_id)
            # A child or independent writer can change the entrypoint.
            # Wait outside admission and reread the binding and latest input.
            await lease.released.wait()
        return None

    async def _on_completion(self, session_id: str, completion: RequestCompletion) -> None:
        """Also observe direct chat in the build session when publication fails."""
        if (self.db is None or self.session_mgr is None or completion.operation != "message"
                or completion.input_request_id != completion.request_id):
            return
        lock_admission = self.session_mgr.completion_storage_admission
        updates = []
        try:
            rows = await self._await_projection_store(
                self.db.get_applications_for_session, session_id, lock_admission=lock_admission,
            )
            for candidate in rows:
                updated = await self._await_projection_store(
                    self._project_completion, candidate["id"], session_id, completion, lock_admission,
                )
                if updated is not None:
                    updates.append(updated)
        except DatabaseLockAdmissionClosed:
            self._shutdown_builds[session_id, completion.input_request_id] = completion
            return
        # A subscriber may submit more build work. It never holds the
        # projection lock while that work emits its own progress/completion.
        for updated in updates:
            await self._broadcast_application("application_updated", updated)

    async def confirm_shutdown_projections(self, *, lock_timeout: float = 5.0) -> None:
        """Finish interrupted completion observers after the original writers retire."""
        db = self._require_db()
        admission = DatabaseLockAdmission(wait_budget=lock_timeout)
        for key, completion in tuple(self._shutdown_builds.items()):
            session_id, _ = key
            # SQLite can refuse BEGIN even after the process-local lock was
            # acquired. Let that refusal retain this receipt for shutdown.
            for app in await db.get_applications_for_session(session_id, lock_admission=admission):
                await self._project_completion(app["id"], session_id, completion, admission)
            del self._shutdown_builds[key]

    # ---------------------------------------------------------------- prompts

    @staticmethod
    def _maintenance_brief(row: dict[str, Any], *, initialize: bool) -> str:
        git = (
            "Only for this untouched new project: unless disabled, after validation run git init at this root and commit the initial version."
            if initialize else
            "No local repo: stay unversioned unless explicitly requested. Review files/ignores and commit a confirmed baseline separately before edits."
        )
        return f"""Build session for "{row['name']}" (account {row['user_id']}, App {row['id']}).
Project: {row['app_dir']} | entry: `{row['entrypoint']}` | served at apps/{row['id']}/.
- Check README or project notes against current source first. Trace entry, resources, storage, scripts and external bindings. Never regenerate from chat.
- Preserve existing work, links, IDs, keys, data semantics and unrelated behavior. Stop affected writes on conflict or missing evidence. Update notes for facts code cannot convey.
- Static iframe: no frontend build. Use relative URLs from the actual document base. Reserve app-root api/ and agent/. Never serve from .git or store private material in source.
- Scope new browser keys by account and App. On read errors stop writes. Real data changes require permission, a consistent backup, trial migration and readback.
- Optional backend: executable root start.sh must exec a foreground server on 127.0.0.1:$PORT. Browser calls app-root api/ (forwarded to /api/). Data in $APP_DATA_DIR.
- Optional executable root install.sh: idempotent dependencies in $APP_RUNTIME_DIR. Check and fix execute bits when needed.
- Agent access if needed: import {{createAgentClient}} from './agent/client.js' at app root. Use const client = createAgentClient(), client.ask({{message}}) or client.chat({{message}}, {{onEvent}}).
- Reuse conversation_id. Keep request_id and status_url. On timeout/disconnect check observation or client.status(receipt), never auto-resend.
- Backend Agent calls: $OCTOPUS_AGENT_API with X-Octopus-App-Token: $OCTOPUS_APP_TOKEN. Never expose tokens.
- Before edits check staged, unstaged and untracked files. Only use a worktree rooted at the real project root. Leave parent/nested repos, layout, config, branches and remotes alone.
- {git}
- Recover only authorized files/hunks, including additions. No blanket reset/clean. Without Git preserve affected sources outside the project as needed and repair in place. HEAD changes limit Rewind.
- Verify entry, references and syntax. Test backend APIs and restart/readback with isolated data. With authorized browser access check original URL, console, old actions and preferences.
- Review the diff. Commit only separable, verified changes including required assets, lockfiles, executable scripts, tests and notes. Exclude credentials, user content, caches, logs and test output.
- No push or empty commits. For questions, failed checks, unavailable Git or inseparable edits skip commit. Preserve work and index on failure, never rerun the build for Git.
- Report changes, actual checks, untested steps and how to verify them, plus short commit ID or reason for no commit."""

    @classmethod
    def compose_build_prompt(cls, row: dict[str, Any], instructions: str = "") -> str:
        return (
            f"Build a web application called \"{row['name']}\".\n\n"
            f"What the user wants:\n{row['description']}\n{instructions.strip()}\n\n"
            "Recheck before writing. Initialize only if still empty and untouched. If work appeared, "
            "inspect and extend it in place, preserving its versioning policy.\n"
            "Ship responsive STATIC FILES for desktop and phone with finished styling and empty states. "
            "Use plain HTML/CSS/JS and directly loadable assets. Supply a square icon.svg legible at 22px "
            "or a local icon link. Also link apple-touch-icon.png using a RELATIVE URL: "
            "opaque full-bleed 180x180 square PNG, no rounding or SVG.\n\n"
            + cls._maintenance_brief(row, initialize=True)
        )

    @classmethod
    def compose_change_prompt(cls, row: dict[str, Any], request: str) -> str:
        return (
            f"Maintain the existing project in place. Change only what is requested:\n{request}\n\n"
            + cls._maintenance_brief(row, initialize=False)
        )

    # -------------------------------------------------------------- broadcast

    async def broadcast_application(self, kind: str, row: dict[str, Any] | None) -> None:
        await self._broadcast_application(kind, row)

    async def _broadcast_application(self, kind: str, row: dict[str, Any] | None) -> None:
        if self.session_mgr is None or row is None:
            return
        if kind == "application_created":
            await self._deliver_application(kind, row)
            return
        app_id = row["id"]
        if app_id in self._publications:
            return  # The original publisher rereads after this subscriber.
        db = self._require_db()
        lock_admission = self.session_mgr.completion_storage_admission

        async def publish() -> None:
            try:
                current = await self._await_projection_store(
                    db.get_application, app_id, include_latest_build=True, lock_admission=lock_admission,
                )
                last_row = row
                archive_requested = kind == "application_archived"
                while True:
                    if current is None:
                        notice = "application_deleted"
                    else:
                        archived = current["archived"] and (archive_requested or not last_row["archived"])
                        notice = "application_archived" if archived else "application_updated"
                        last_row = current
                        archive_requested = False
                    try:
                        await self._deliver_application(notice, last_row)
                    except Exception as error:
                        # A subscriber may have committed another effect before failing.
                        logger.error("Application notification failed app=%s kind=%s\n%s", app_id, notice,
                                     exception_diagnostic(error, secrets=(settings.auth_token,)))
                    latest = await self._await_projection_store(
                        db.get_application, app_id, include_latest_build=True, lock_admission=lock_admission,
                    )
                    if latest == current:
                        break
                    current = latest
            except DatabaseLockAdmissionClosed:
                pass
            finally:
                self._publications.pop(app_id, None)

        task = asyncio.create_task(publish(), name=f"application-publish-{app_id}")
        self._publications[app_id] = task
        self.session_mgr._own_task(task)
        await asyncio.shield(task)

    async def _deliver_application(self, kind: str, row: dict[str, Any]) -> None:
        """Push a row change to every WS client. No `session_id` key: these are
        global events (the sidebar shows applications regardless of which
        session is open), and the client's snapshot-dedup only applies to
        events that carry one."""
        if self.session_mgr is None or row is None:
            return
        await self.session_mgr._broadcast(
            {"type": kind, "application_id": row["id"], "application": self.presentation(row)},
            # As for agents: the row carries its owner, so the frame says whose
            # it is rather than leaving the bus to guess from a session that
            # is not there (multi-tenancy.md §7).
            user_id=row.get("user_id"),
            wrap_required_cancellation=True,
        )


application_manager = ApplicationManager()
