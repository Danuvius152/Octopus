"""Account-owned vault registrations; no discovery or content on ordinary turns."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import tempfile
import threading
import uuid
import weakref
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import anyio

from ..aio import complete_cleanup
from ..config import settings
from ..fs_sync import sync_directory
from ..monitor.files import overlaps_metrics
from ..service_health import ServiceHealth
from ..service_installation import (
    InstallationError,
    check_wiki_installation_paths,
    guard_vault,
)
from ..workspace import user_root
from . import job_events, protocols, storage
from .store import WikiDatabaseBusy, WikiError, WikiStore

logger = logging.getLogger(__name__)


def _recovery_failure(error: BaseException) -> WikiError:
    if isinstance(error, WikiDatabaseBusy):
        return WikiDatabaseBusy(str(error), error.status)
    status = 409 if isinstance(error, WikiError) and error.status == 409 else 503
    return WikiError(f"Wiki recovery failed; durable evidence retained: {error}", status)


@dataclass(eq=False)
class Construction:
    owner: str | None
    state: Path
    config: dict
    owner_epoch: int
    incarnation: int
    revoked: bool = False
    done: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    cleanup_gate: Any = field(default_factory=threading.Lock)
    candidate: WikiStore | None = None
    failure: BaseException | None = None




class WikiRegistry:
    def __init__(self) -> None:
        self.health = ServiceHealth()
        self._lock = threading.RLock()
        self._stores: dict[tuple, WikiStore] = {}
        self._task: asyncio.Task | None = None
        self._stopping: asyncio.Event | None = None
        self._account_locks: dict[str, threading.RLock] = {}
        self._binding_changes: dict[Path, threading.Event] = {}
        self._dispatch_changes: weakref.WeakValueDictionary[tuple[Path, str], threading.Event] = weakref.WeakValueDictionary()
        self._blocked: set[str | None] = set()
        self._retired_stores: dict[WikiStore, str | None] = {}
        self._owner_epochs: dict[str | None, int] = {}
        self._drained: dict[str | None, tuple[int, int]] = {}
        self._constructing: dict[Construction, None] = {}
        self._construction_generation = 0
        self._incarnation = 0
        self._closing = False
        self._admission_closed = False
        self._sync_operations: set[asyncio.Task] = set()
        # Ordinary Wiki calls may all wait on vault.lock. Keep them off the
        # executor used for backend socket checks and the lock holder's exit.
        self._wiki_threads = anyio.CapacityLimiter(32)
        self._dispatch_lock = threading.RLock()
        self._stopped = False
        self._stop_operations = 0
        self._stop_drained = False
        self._starting: object | None = None
        self._close_gate = threading.Lock()
        self._drain_locks: dict[str | None, Any] = {}
        self._recoveries = None
        # One startup recovery result per vault in this service generation.
        # A failed pipeline remains closed for explicit owner recovery.
        self._recovery_results: dict[tuple[str, str], BaseException | None] = {}
        self._previous_writers_retired = False

    @property
    def idle(self) -> bool:
        """Released retired stores are history, not outstanding writer owners."""
        return not self.drain_blockers()

    def drain_blockers(self) -> tuple[str, ...]:
        try:
            with self.handoff_guard():
                return ()
        except WikiError as error:
            return (str(error),)

    @contextlib.contextmanager
    def handoff_guard(self):
        """Freeze admission across threads through final observation and sealing."""
        if not self._lock.acquire(blocking=False):
            raise WikiError("Wiki registry admission is busy", 409)
        try:
            with self._dispatch_lock:
                with self._idle_stores() as observation:
                    yield observation
        finally:
            self._lock.release()

    @contextlib.contextmanager
    def _idle_stores(self):
        if (self._constructing or self._sync_operations or self._starting is not None
                or self._stop_operations or self._closing or self._blocked):
            raise WikiError("Wiki construction, transition, scheduled synchronization or cleanup remains owned", 409)
        with contextlib.ExitStack() as gates:
            if self._recoveries is not None:
                gates.enter_context(self._recoveries.handoff_guard())
            # A finished borrow or even a transient construction can have
            # published a delivery since the off-loop ledger observation.
            stores = dict.fromkeys((*self._stores.values(), *self._retired_stores))
            yield (self._incarnation, self._construction_generation,
                   tuple((store, gates.enter_context(store.handoff_guard())) for store in stores))

    def begin_shutdown(self) -> None:
        """Seal ordinary work while leaving final synchronization to stop()."""
        with self.handoff_guard():
            self._admission_closed = True
            for store in dict.fromkeys((*self._stores.values(), *self._retired_stores)):
                store.close_admission()
            if self._stopping is not None:
                self._stopping.set()

    def dispatch(self, operation, *args, name=None):
        """A registered owner may transfer cleanup after ordinary admission stops."""
        with self._dispatch_lock:
            if (self._admission_closed or self._closing
                    or self._stopped and asyncio.current_task() not in self._sync_operations):
                raise WikiError("Wiki synchronization admission is closed", 503)
            task = asyncio.create_task(operation(*args), name=name)
            self._sync_operations.add(task)
            task.add_done_callback(self._operation_done)
            return task

    def _operation_done(self, task):
        with self._dispatch_lock:
            self._sync_operations.discard(task)

    async def run_sync(self, function, *args, **kwargs):
        """Own a dispatched thread before it can start or acquire a Store."""
        async def ordinary():
            with anyio.CancelScope(shield=True):
                return await anyio.to_thread.run_sync(partial(function, *args, **kwargs), limiter=self._wiki_threads)

        return await self._join_thread(self.dispatch(ordinary))

    async def run_locked(self, function):
        """Only for the Sapphire owner already holding the cross-request vault lock."""
        return await self._join_thread(self.dispatch(asyncio.to_thread, function))

    async def _join_thread(self, operation):
        async def join():
            return await asyncio.shield(operation)

        return await complete_cleanup(join())

    def bind_health(self, health: ServiceHealth) -> None:
        """A new service generation may bind only after every old owner exits."""
        if not self._close_gate.acquire(blocking=False):
            raise WikiError("Wiki cleanup must finish before binding service health", 503)
        try:
            with self._lock:
                self.health.require_healthy()
                health.require_healthy()
                if self.health is health:
                    return
                self._check_reopen()
                if (self._stores or self._retired_stores or self._constructing or self._task is not None
                        or self._recoveries is not None and not self._recoveries.is_drained()):
                    raise WikiError("Wiki owners must finish cleanup before binding service health", 503)
                self.health = health
                # A retained manager keeps its old health and its closed gates.
                self._recoveries = None
                self._recovery_results.clear()
                self._previous_writers_retired = False
        finally:
            self._close_gate.release()



    def _advance(self, user_id):
        self._owner_epochs[user_id] = self._owner_epochs.get(user_id, 0) + 1
        for permit in self._constructing:
            if permit.owner == user_id:
                permit.revoked = True

    def begin_transition(self, user_id):
        """Stop admission immediately; block() separately confirms the drain."""
        with self._account_lock(user_id), self._lock:
            self._invalidate_binding(self.state(user_id).resolve())
            self._blocked.add(user_id)
            self._advance(user_id)

    def _account_lock(self, user_id):
        key = str(self.state(user_id).resolve())
        with self._lock:
            return self._account_locks.setdefault(key, threading.RLock())

    def states(self, *, include_blocked: bool = False):
        """Only account registrations participate in online recovery and work.

        The historical wiki_dir is retained for explicit inspection and
        installation ownership checks. It has no inferred user or worker.
        """
        states = [(path.parent.name, path) for path in Path(settings.users_root).expanduser().glob("*/wiki")]
        if include_blocked:
            return states
        return [(user_id, state) for user_id, state in states if user_id not in self._blocked]

    def configured_users(self):
        return [owner for owner, state in self.states() if (state / "config.json").is_file()]

    def block(self, user_id):
        with self._lock:
            gate = self._drain_locks.setdefault(user_id, threading.Lock())
        with gate:
            self._block(user_id)

    def _block(self, user_id):
        with self._account_lock(user_id), self._lock:
            self._blocked.add(user_id)
            self._advance(user_id)
            epoch = self._owner_epochs[user_id]
            incarnation = self._incarnation
            pending = [permit for permit in self._constructing if permit.owner == user_id]
            captured = [self._stores.pop(key) for key in list(self._stores) if key[0] == user_id]
            captured.extend(store for store, owner in self._retired_stores.items() if owner == user_id)
            self._retired_stores.update((store, user_id) for store in captured)
        for permit in pending:
            if not permit.finished.wait(30):
                raise WikiError("Wiki constructor cleanup is unconfirmed; owner remains blocked", 503)
            self._dispose(permit)
        for store in captured:
            store.close()
        with self._lock:
            if self._owner_epochs[user_id] != epoch or self._incarnation != incarnation or any(permit.owner == user_id for permit in self._constructing):
                raise WikiError("Wiki transition changed during drain; retry cleanup", 503)
            self._retired_stores = {store: owner for store, owner in self._retired_stores.items() if owner != user_id}
            self._drained[user_id] = epoch, incarnation

    def unblock(self, user_id):
        with self._account_lock(user_id), self._lock:
            if self._closing or (user_id in self._blocked and self._drained.get(user_id) != (self._owner_epochs.get(user_id, 0), self._incarnation)):
                raise WikiError("Wiki transition cleanup is not confirmed", 503)
            if any(permit.owner == user_id for permit in self._constructing):
                raise WikiError("Wiki constructors are still draining", 503)
            self._advance(user_id)
            self._blocked.discard(user_id)

    def state(self, user_id: str | None) -> Path:
        return (
            user_root(user_id) / "wiki"
            if user_id
            else Path(settings.wiki_dir).expanduser()
        )

    def config(self, user_id: str | None, *, require_root=True) -> dict[str, Any]:
        return protocols.read_registration(self._checked_state(user_id), require_root=require_root)

    def _checked_state(self, user_id: str | None, *, root: Path | None = None, status_code: int = 503) -> Path:
        state = self.state(user_id).resolve()
        try:
            check_wiki_installation_paths(state, root=root, config=settings)
        except InstallationError as error:
            raise WikiError(str(error), status_code) from error
        return state

    def configure(
        self,
        user_id: str | None,
        root: Path,
        curator_agent_id: str,
        app_id: str | None = None,
        *,
        authorize=None,
        publication=contextlib.nullcontext,
    ) -> dict[str, Any]:
        self.health.require_healthy()
        account = self._account_lock(user_id)
        root = root.expanduser().resolve()
        if overlaps_metrics(root):
            raise WikiError("Wiki vault overlaps instance metrics", 409)
        state = self._checked_state(user_id, root=root, status_code=409)
        with account, self._lock:
            if not self._allowed(user_id):
                raise WikiError("Wiki registration is unavailable during account transition", 503)
            permit = Construction(user_id, state, {}, self._owner_epochs.get(user_id, 0), self._incarnation)
            self._constructing[permit] = None
            self._construction_generation += 1
        try:
            with account:
                if permit.revoked:
                    raise WikiError("Wiki registration was revoked before commit", 503)
                state.mkdir(parents=True, exist_ok=True, mode=0o700)
                with self._registration_lock(state, shared=False):
                    if authorize:
                        authorize()
                    with contextlib.ExitStack() as stack:
                        def publish():
                            stack.enter_context(publication())

                        config = self._configure(state, root, curator_agent_id, app_id, authorize, publish)
        finally:
            try:
                self._dispose(permit)
            finally:
                permit.finished.set()
        try:
            self.store(user_id)
        except Exception as exc:
            raise WikiError("Wiki registration committed, but Store initialization failed; retry the same registration", 503) from exc
        return config

    def dispatch_change(self, store, job_id):
        """Subscribe under the account lock before handing work to the event loop."""
        return self._dispatch_changes.setdefault((store.state.resolve(), job_id), threading.Event())

    def archive_changes(self, store, job_id):
        """Subscribe inside registered(). Only live checks retain per-job signals."""
        state = store.state.resolve()
        binding = self._binding_changes.setdefault(state, threading.Event())
        return binding, self.dispatch_change(store, job_id)

    def invalidate_dispatch(self, store, job_id):
        # The same account lock orders subscription and requeue. Fence the
        # outstanding checks before publishing the new generation to SQLite.
        if signal := self._dispatch_changes.pop((store.state.resolve(), job_id), None):
            signal.set()

    def _invalidate_binding(self, state):
        # The account lock orders subscriptions against publication. If the
        # rename fails, only outstanding checks are conservatively invalidated.
        if signal := self._binding_changes.pop(state, None):
            signal.set()

    def _configure(self, state, root, curator_agent_id, app_id, authorize, publish):
        if not root.is_dir():
            raise WikiError("Vault root must be an existing directory")
        config_path = state / "config.json"
        old = protocols.read_registration(state) if config_path.exists() or config_path.is_symlink() else None
        if old and Path(old["root"]).resolve() != root:
            raise WikiError(
                "Changing the authoritative vault requires a separate migration", 409
            )
        database = state / "index.sqlite3"
        binding = None
        if old or database.exists() or database.is_symlink():
            binding = protocols.registration_preflight(state, complete=old is None, health=self.health)
        if binding is not None and (binding["root"] != str(root) or old and binding["vault_id"] != old["vault_id"]):
            raise WikiError("Wiki ledger belongs to another root or vault binding; durable state retained", 409)
        vault_id = old["vault_id"] if old else binding["vault_id"] if binding else str(uuid.uuid4())
        try:
            uuid.UUID(vault_id)
        except (ValueError, TypeError, AttributeError) as exc:
            raise WikiError("Wiki ledger has an invalid vault binding; durable state retained", 503) from exc
        # First registration binds the root before config.json exists. Order
        # retirement before the first claim or after the whole publication.
        if not old:
            publish()
        try:
            guard_vault(settings, root, state, bind=True, health=self.health, authorize=authorize)
        except InstallationError as error:
            raise WikiError(str(error), 409) from error
        if not old and binding is None:
            self._create_ledger(root, state, vault_id, authorize)
        elif not old:
            # A prior process may have stopped immediately after link(), before
            # confirming its namespace. Complete that sync before config exists.
            with storage.file_effect(self.health):
                with database.open("rb") as handle:
                    os.fsync(handle.fileno())
                self._sync_parents(state)
        config = {
            "root": str(root),
            "curator_agent_id": curator_agent_id,
            "app_id": app_id,
            "vault_id": vault_id,
        }
        same = old and all(config[key] == old.get(key) for key in config)
        config |= {"registration_protocol": 1,
                   "registration_generation": old["registration_generation"] if same else uuid.uuid4().hex}
        if old == config:
            if authorize:
                authorize()
            with storage.file_effect(self.health):
                self._sync_config(state)
            return config
        temporary = None
        try:
            with storage.file_effect(self.health):
                with tempfile.NamedTemporaryFile(
                    dir=state, mode="w", encoding="utf-8", delete=False
                ) as handle:
                    temporary = Path(handle.name)
                    json.dump(config, handle, ensure_ascii=False)
                    handle.flush()
                    os.fsync(handle.fileno())
                if old:
                    publish()
                if authorize:
                    authorize()
                self._invalidate_binding(state)
                os.replace(temporary, state / "config.json")
                self._sync_config(state)
        finally:
            if temporary is not None:
                with contextlib.suppress(OSError):
                    temporary.unlink(missing_ok=True)
        return config

    def _create_ledger(self, root, state, vault_id, authorize):
        """The registration lock owns first creation through config publication."""
        temporary = None
        try:
            with storage.file_effect(self.health):
                descriptor, name = tempfile.mkstemp(prefix=".index-", suffix=".sqlite3", dir=state)
                temporary = Path(name)
                os.close(descriptor)
            WikiStore.create_database(root, state, vault_id, temporary, health=self.health)
            with storage.file_effect(self.health):
                with temporary.open("rb") as handle:
                    os.fsync(handle.fileno())
                if authorize:
                    authorize()
                try:
                    os.link(temporary, state / "index.sqlite3")
                except FileExistsError as exc:
                    raise WikiError("Wiki ledger appeared during registration; retained without replacement", 409) from exc
                temporary.unlink()
                self._sync_parents(state)
        finally:
            if temporary is not None:
                # An unpublished private file carries no business facts. Its
                # cleanup is independent of the published database's durability.
                with contextlib.suppress(OSError):
                    temporary.unlink(missing_ok=True)

    @staticmethod
    def _sync_config(state):
        with (state / "config.json").open("rb") as handle:
            os.fsync(handle.fileno())
        WikiRegistry._sync_parents(state)

    @staticmethod
    def _sync_parents(path):
        for parent in (path, *path.parents):
            sync_directory(parent)

    def store(self, user_id: str | None) -> WikiStore:
        return self._store(user_id)

    @contextlib.contextmanager
    def using(self, user_id):
        """Prepare outside business locks, then retain exactly this generation."""
        store = self.store(user_id)
        with store.operation():
            with self.registered(user_id, store) as registration:
                captured = dict(registration)
            yield store, captured

    @contextlib.contextmanager
    def registered(self, user_id, store, registration=None, *, caller=None):
        """Protect a captured binding; never construct or switch Stores here."""
        with self._account_lock(user_id), self.registration_lock(user_id):
            self.health.require_healthy()
            if not self._allowed(user_id):
                raise WikiError("Wiki Store unavailable during account transition", 503)
            current = self.config(user_id)
            if (store.state.resolve() != self.state(user_id).resolve()
                    or str(store.root.resolve()) != current["root"]
                    or store.vault_id != current["vault_id"]
                    or store.registration_generation != current["registration_generation"]
                    or registration is not None and registration != current):
                from .maintenance_selections import error

                raise error("registration_changed", "Wiki registration changed; retry with the current Store", 409)
            if caller is not None:
                caller.require_binding(current)
            yield current

    def recoveries(self):
        from .recovery import RecoveryManager

        with self._lock:
            if self._recoveries is None:
                if self._closing or self._stopped:
                    raise WikiError("Wiki recovery owners are unavailable during cleanup", 503)
                self._recoveries = RecoveryManager(self)
            return self._recoveries

    def publish_recovery(self, user_id, store, permit, completion, caller):
        """Publish the verified same-observer receiver after its durable receipt."""
        from . import recovery_state
        from .history import WikiHistory
        from .recovery import RecoveryRootUnavailable

        with WikiHistory(store).locked(shared=True), self._account_lock(user_id), self.registration_lock(user_id), self._lock, store.events._lock:
            config = self.config(user_id, require_root=False)
            if (permit.handle.thread is not None or config != permit.config
                    or permit.manager.registry is not self or store.events is not permit.observer
                    or store._recovery is not permit or self._closing or self._stopped or self._admission_closed
                    or user_id not in self._blocked
                    or self._drained.get(user_id) != (self._owner_epochs.get(user_id, 0), self._incarnation)):
                raise WikiError("Filesystem recovery publication binding or drain changed", 503)
            try:
                with store.connect() as db:
                    db.execute("BEGIN")
                    receiver = permit.check_handoff(db, completion)
                    job_events.require(db)
            except RecoveryRootUnavailable as error:
                permit.handle.retain_handoff_loss(error)
                raise
            key = self._key(user_id, self.state(user_id).resolve(), config)
            recovery_key = (str(store.state.resolve()), store.vault_id)
            permit.manager._require_open()
            caller.require_access()
            permit.handle.drain()
            # Install the receiver while admission remains sealed. A crash
            # before installation must leave the cold-open fence in place.
            try:
                with receiver.connect() as db:
                    receiver.check(db)
                    # A cold open may have stopped before classifying jobs.
                    # Commit its writes under the same authority as publication.
                    if recovery_key not in self._recovery_results or self._recovery_results[recovery_key] is not None:
                        self._recover_jobs(user_id, store, config, db=db)
                    permit.handle.check_root()
                    if db.execute("UPDATE filesystem_state SET uncertain=NULL WHERE singleton=1 AND uncertain=?",
                                  (permit.pending_publication,)).rowcount != 1:
                        raise WikiError("Filesystem recovery transfer evidence changed", 503)
                    recovery_state.audit(db, completion["id"], completion["generation"], "published",
                                         {"completion_receipt": completion["completion_receipt"]})
                    store._on_retired = self._collect_retired
                    receiver.recovery = None
                    store._recovery = None
                    self._stores[key] = store
                    permit.manager._require_open()
                    caller.require_access()
                    permit.handle.check_root()
            except BaseException as error:
                self._stores.pop(key, None)
                store._recovery = permit
                receiver.recovery = permit.handle.handoff_permit
                if isinstance(error, RecoveryRootUnavailable):
                    permit.handle.retain_handoff_loss(error)
                raise
            self._recovery_results[recovery_key] = None
            self._advance(user_id)
            permit.handle.published = True
            self._blocked.discard(user_id)

    def _allowed(self, user_id):
        return user_id not in self._blocked and not self._closing and not self._stopped and not self._admission_closed

    def _collect_retired(self, store):
        """Only confirmed retired owners leave the retained-resource set."""
        with self._lock:
            if store._retired and not store._users and store._events_released:
                self._retired_stores.pop(store, None)

    @staticmethod
    def _key(user_id, state, config):
        return (user_id, str(state), config["root"], config["vault_id"],
                config.get("curator_agent_id"), config.get("app_id"), config.get("registration_generation"))

    def _store(self, user_id):
        self.health.require_healthy()
        account = self._account_lock(user_id)
        outer_account = account._is_owned()
        state = self.state(user_id).resolve()
        from .history import _owners

        outer_history = str(state) in getattr(_owners, "held", set())
        with account:
            with self._lock:
                if not self._allowed(user_id):
                    raise WikiError("Wiki Store unavailable during account transition", 503)
            # Ordinary reads must not create state for an unregistered owner.
            # The actual capture rechecks both gate and config under the lock.
            self.config(user_id)
            with self.registration_lock(user_id), self._lock:
                if not self._allowed(user_id):
                    raise WikiError("Wiki Store unavailable during account transition", 503)
                config = self.config(user_id)
                key = self._key(user_id, state, config)
                existing = self._stores.get(key)
                if existing is not None and not existing._retired:
                    return existing
                failure = self._recovery_results.get((str(state), config["vault_id"]))
                if failure is not None:
                    raise _recovery_failure(failure) from failure
                if outer_account or outer_history:
                    raise WikiError("Prepare the current Wiki Store before entering locked work", 503)
                waiting = next((entry for entry in self._constructing if entry.owner == user_id
                                and entry.state == state and entry.config.get("vault_id") == config["vault_id"]), None)
                if waiting is None:
                    permit = Construction(user_id, state, config, self._owner_epochs.get(user_id, 0), self._incarnation)
                    self._constructing[permit] = None
                    self._construction_generation += 1
        if waiting is not None:
            if not waiting.finished.wait(30):
                raise WikiError("Wiki recovery is still running; ordinary access remains closed", 503)
            if waiting.failure is not None and not waiting.revoked and waiting.config == config:
                raise _recovery_failure(waiting.failure) from waiting.failure
            return self._store(user_id)
        candidate = None
        retire = []
        try:
            binding = protocols.registration_preflight(state, health=self.health)
            if binding is not None and binding != {"root": config["root"], "vault_id": config["vault_id"]}:
                raise WikiError("Wiki ledger registration binding changed; durable state retained", 503)
            try:
                guard_vault(settings, Path(config["root"]), state, health=self.health)
            except InstallationError as error:
                raise WikiError(str(error), 503) from error
            def acquired(store):
                permit.candidate = store
                store._on_retired = self._collect_retired
                # Publication rechecks this captured binding and the permit
                # after construction completes.
                store.registration_generation = config["registration_generation"]

            candidate = WikiStore(Path(config["root"]), state, config["vault_id"], on_construct=acquired,
                                  health=self.health, defer_recovery=True)
            with candidate.connect() as db:
                protocols.require_store_reader(db)
                protocols.require_registration(db)
            self._prepare_store(candidate, permit)
            with account, self.registration_lock(user_id), self._lock:
                self._require_construction(permit)
                winner = self._stores.get(key)
                if winner is None or winner._retired:
                    if winner is not None:
                        self._retired_stores[winner] = user_id
                    winner = candidate
                    candidate.registration_generation = config["registration_generation"]
                    self._stores[key] = candidate
                    candidate = None  # Ownership transfers before the permit can complete.
                    permit.candidate = None
                for previous in list(self._stores):
                    if previous[:2] == key[:2] and previous != key:
                        old = self._stores.pop(previous)
                        self._retired_stores[old] = user_id
                        retire.append(old)
            for old in retire:
                old.retire()
            return winner
        except BaseException as error:
            permit.failure = error
            raise
        finally:
            try:
                self._dispose(permit)
            finally:
                permit.finished.set()

    def _require_construction(self, permit):
        if (permit.revoked or permit.owner_epoch != self._owner_epochs.get(permit.owner, 0)
                or permit.incarnation != self._incarnation or not self._allowed(permit.owner)
                or self.config(permit.owner) != permit.config):
            raise WikiError("Wiki construction or registration changed before admission", 503)

    def _prepare_store(self, candidate, permit):
        """Recover only the captured candidate; never borrow our unpublished Store."""
        from .history import WikiHistory

        user_id, config = permit.owner, permit.config
        with self._account_lock(user_id), self.registration_lock(user_id), self._lock:
            self._require_construction(permit)
        # Recovery results can be reused across candidates. Ledger admission belongs to each Store.
        with candidate.connect() as db:
            db.execute("BEGIN")
            job_events.require(db)
        key = (str(candidate.state.resolve()), config["vault_id"])
        if key in self._recovery_results:
            if error := self._recovery_results[key]:
                raise _recovery_failure(error) from error
            # A later application writer may have left a pending intent
            # after this vault's successful recovery was cached.
            with candidate.connect() as db:
                withdrawing = protocols.require_store_reader(db)
                checked = db.execute("SELECT checked_at FROM index_state WHERE singleton=1").fetchone()[0]
            if withdrawing or protocols.external_pending(candidate.state):
                WikiHistory(candidate).recover()
            if checked is None:
                candidate.refresh()
            return
        try:
            WikiHistory(candidate).recover()
            candidate.refresh()
        except WikiDatabaseBusy:
            # The next construction can resume from the durable journal.
            raise
        except BaseException as error:
            self._recovery_results[key] = error
            raise
        # Registration may change while history or indexing is running. Only a
        # still-valid permit may classify jobs or stamp old-writer retirement.
        with WikiHistory(candidate).locked(shared=True), self._account_lock(user_id), self.registration_lock(user_id), self._lock:
            self._require_construction(permit)
            try:
                self._recover_jobs(user_id, candidate, config)
            except WikiDatabaseBusy:
                raise
            except BaseException as error:
                self._recovery_results[key] = error
                raise
            self._recovery_results[key] = None

    def _recover_jobs(self, user_id, store, config, *, db=None):
        """Classify original work before either cold-open path admits a claim."""
        from .jobs import WikiJobs

        jobs = WikiJobs(user_id, store=store, registration=config)
        jobs.recover_jobs(previous_writers_retired=self._previous_writers_retired, db=db)

    def _dispose(self, permit):
        with permit.cleanup_gate:
            if permit.done.is_set():
                return
            try:
                if permit.candidate is not None:
                    permit.candidate.close()
            except BaseException:
                # Keep the resource and failed permit reachable for confirmed
                # cleanup; another request must not publish over this owner.
                self.begin_transition(permit.owner)
                raise
            with self._lock:
                permit.candidate = None
                self._constructing.pop(permit, None)
                permit.done.set()

    @contextlib.contextmanager
    def registration_lock(self, user_id, *, shared=True):
        """Does not acquire account/history locks or construct a Store."""
        with self._registration_lock(self._checked_state(user_id), shared=shared):
            yield

    @contextlib.contextmanager
    def _registration_lock(self, state: Path, *, shared: bool):
        path = state / "config.lock"
        try:
            descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o666)
        except OSError as exc:
            raise WikiError("Wiki registration lock unavailable; state retained", 503) from exc
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            except OSError as exc:
                raise WikiError("Wiki registration lock unavailable; state retained", 503) from exc
            try:
                yield
            finally:
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_UN)
                except OSError as exc:
                    raise WikiError("Wiki registration unlock failed; state retained", 503) from exc
        finally:
            os.close(descriptor)


    def close(self) -> None:
        with self._close_gate:
            with self._lock:
                self._closing = True
                self._incarnation += 1
                pending = list(self._constructing)
                for permit in pending:
                    permit.revoked = True
                captured = [*self._stores.values(), *self._retired_stores]
                self._retired_stores.update((store, key[0]) for key, store in self._stores.items())
                self._stores.clear()
            if self._recoveries is not None:
                self._recoveries.close()
            for permit in pending:
                if not permit.finished.wait(30):
                    raise WikiError("Wiki construction cleanup is unconfirmed; registry remains closed", 503)
                self._dispose(permit)
            for store in captured:
                store.close()
            with self._lock:
                self._retired_stores.clear()
                self._closing = False

    def _check_reopen(self):
        if (self._closing or self._constructing or self._sync_operations or self._starting is not None
                or self._stop_operations or (self._stopped and not self._stop_drained)):
            raise WikiError("Wiki registry cleanup must finish before reopening", 503)

    def resume_access(self):
        with self._lock:
            self._check_reopen()
            self.health.require_healthy()
            if self._recoveries is not None and self._recoveries.is_drained():
                self._recoveries.resume()
            self._incarnation += 1
            self._stopped = False
            self._admission_closed = False

    async def reconcile(self, *, initial=False) -> list[dict]:
        """Startup/periodic compensation; never called by an ordinary query."""
        def run():
            states = self.states()
            results = []
            for user_id, state in states:
                if not (state / "config.json").is_file():
                    continue
                try:
                    store = self.store(user_id)
                    if not initial:
                        store.refresh()
                    results.append({"user_id": user_id, **store.index_state()})
                except Exception:
                    logger.exception("Wiki reconciliation failed for account=%s", user_id)
            return results

        return await self.run_sync(run)

    async def start(self, *, paused: bool = False, previous_writers_retired: bool = False) -> None:
        with self._lock:
            self._check_reopen()
            if self._task is not None:
                return
            self.resume_access()
            self._previous_writers_retired = previous_writers_retired
            starting = self._starting = object()
            incarnation = self._incarnation
        try:
            await self.reconcile(initial=True)
            with self._lock:
                if self._incarnation != incarnation or self._stopped or self._closing:
                    raise WikiError("Wiki startup was revoked before publication", 503)
                if not paused:
                    self.start_reconciler()
        finally:
            with self._lock:
                if self._starting is starting:
                    self._starting = None

    def start_reconciler(self) -> None:
        with self._lock:
            if self._stopped or self._closing or self._admission_closed:
                raise WikiError("Wiki registry is stopping", 503)
            if self._task is None:
                self._stopping = asyncio.Event()
                self._task = asyncio.create_task(self._run(), name="wiki-index-sync")

    async def _run(self) -> None:
        assert self._stopping is not None
        loop = asyncio.get_running_loop()
        reconcile_interval = min(float(settings.wiki_reconcile_seconds), 60.0)
        deadline = loop.time() + reconcile_interval
        while not self._stopping.is_set():
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=0.25)
                break
            except TimeoutError:
                pass
            if not self._lock.acquire(blocking=False):
                continue
            try:
                stores = list(self._stores.values())
            finally:
                self._lock.release()
            for store in stores:
                if self._stopping.is_set():
                    return
                try:
                    await self.run_sync(store.synchronize)
                except Exception:
                    logger.exception("Wiki event processing failed for vault=%s", store.vault_id)
            if self._stopping.is_set():
                return
            if loop.time() >= deadline:
                await self.reconcile()
                reconcile_interval = min(float(settings.wiki_reconcile_seconds), 60.0)
                deadline = loop.time() + reconcile_interval

    async def stop(self) -> None:
        await complete_cleanup(self._stop())

    def _stop_admission(self):
        with self._lock:
            self._incarnation += 1
            for permit in self._constructing:
                permit.revoked = True

    async def _stop(self) -> None:
        # No loop turn may observe a sealed dispatcher with a live producer.
        with self._dispatch_lock:
            self._stop_operations += 1
            self._stop_drained = False
            self._stopped = True
            if self._stopping is not None:
                self._stopping.set()
        drained = False
        try:
            await asyncio.to_thread(self._stop_admission)
            if self._task is not None:
                # Join any ongoing filesystem/database operation before releasing
                # its observer; cancelling to_thread would leave a writer alive.
                await self._task
            self._task = None
            self._stopping = None
            # Includes dispatches not owned by the reconciler loop. A cancelled
            # caller cannot release its thread's original retirement duty.
            # A cancellation can hand off to a distinct retirement task
            # between dispatches. Only registered parents can still add work.
            while operations := tuple(self._sync_operations):
                await asyncio.gather(*(asyncio.shield(task) for task in operations), return_exceptions=True)
            # Writers have retired. Receive the final kernel events while the
            # original observers still exist; a same-bytes replacement must
            # end the old document identity before its watcher is closed.
            with self._lock:
                stores = list(self._stores.values())
            for store in stores:
                await complete_cleanup(asyncio.to_thread(store.synchronize_shutdown))
            await asyncio.to_thread(self.close)
            drained = True
        finally:
            with self._lock:
                self._stop_operations -= 1
                if drained and not self._stop_operations:
                    self._stop_drained = True


registry = WikiRegistry()
