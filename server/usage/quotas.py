"""Current subscription readings, separate from historical usage."""

import asyncio
import math
import sqlite3
from collections.abc import AsyncIterator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from threading import BoundedSemaphore, Lock
from time import monotonic, time
from typing import Literal
from weakref import WeakValueDictionary

from pydantic import BaseModel

from .. import codex_login
from ..database import Database
from ..db.base import DatabaseBusy
from ..harness import get_harness
from ..harness.managed_process import (
    ProbeExitError,
    probe_exit_error,
    retirement_failure,
)
from ..harness.path_observation import Entries, PathObservation, unchanged
from ..harness.quota import (
    Login,
    Provider,
    QuotaWindow,
    Reading,
    Unverified,
    digest,
    label,
    resolve,
)
from ..models import MeasurementStatus

PROBE_SECONDS = 10.0
# Inotify instances are shared by the UID, including ACP. Count even
# abandoned disk reads and queued closes against the quota service's budget.
_watch_slots = BoundedSemaphore(16)
type Mode = Literal["open", "manual"]
type Reason = Literal["unverified", "api_key", "not_provided", "failed"]
type Outcome = Literal["complete", "failed", "cooldown", "busy", "exit_failed", "pending"]


class QuotaSource(BaseModel):
    backend: Provider
    shared: bool
    label: str | None = None
    status: MeasurementStatus = MeasurementStatus.unavailable
    reason: Reason | None = "unverified"
    ordinary_allowed: bool | None = None
    needs_refresh: bool = False
    retry_after: int = 0
    busy: bool = False
    exit_failed: bool = False
    can_refresh: bool = False
    sampled_at: float | None = None
    windows: list[QuotaWindow] = []


class QuotaSnapshot(BaseModel):
    now: float
    sources: list[QuotaSource]


class QuotaRequest(BaseModel, extra="forbid"):
    mode: Mode


class QuotaOperation(BaseModel):
    status: Outcome
    retry_after: int = 0


class QuotaRefresh(BaseModel):
    operations: list[QuotaOperation]


@dataclass(frozen=True, repr=False, eq=False)
class Caller:
    owner: str
    token_hash: str


@dataclass(frozen=True, repr=False)
class Target:
    backend: Provider
    owner: str | None = None
    credential: str | None = None

    def codex_home(self) -> Path | None:
        return Path(codex_login.codex_home_for(self.credential)) if self.credential else None


@dataclass(frozen=True, repr=False)
class Binding:
    target: Target
    login: Login
    publication: bytes | None


@dataclass(frozen=True, repr=False)
class Observation:
    binding: Binding | None = None
    api_key: bool = False


@dataclass(repr=False)
class Overlap:
    """Shared only while file reads overlap, including GETs without a sample."""

    latest: Observation | None = None


def observe(target: Target, publication: bytes | None, api_key: bool, paths: PathObservation) -> Observation:
    try:
        credential = target.credential
        if credential is not None and (not credential or not publication):
            raise Unverified
        login = None if api_key else resolve(target.backend, target.codex_home(), paths)
        if login is None:
            return Observation(api_key=True)
        return Observation(Binding(target, login, publication))
    except (OSError, ValueError, RuntimeError):
        return Observation()


@asynccontextmanager
async def observe_files(
    inputs: dict[Target, tuple[bytes | None, bool]],
) -> AsyncIterator[dict[Target, Observation]]:
    """Keep kernel watches through delivery, including cache hits and API keys."""
    handoff = Lock()
    abandoned = False
    cleanup: ExitStack | None = None

    def read() -> tuple[dict[Target, tuple[Observation, Entries]], PathObservation]:
        nonlocal cleanup
        observed = {}
        with ExitStack() as owned:
            if not _watch_slots.acquire(blocking=False):
                raise OSError("Quota file observation busy")
            owned.callback(_watch_slots.release)
            paths = PathObservation()
            owned.callback(paths.close)
            for target, args in inputs.items():
                with handoff:
                    if abandoned:
                        break
                candidate = observe(target, *args, paths)
                observed[target] = (candidate, paths.take_selection())
            # Cancellation cannot stop a disk read. Transfer only the completed
            # batch, otherwise this worker closes it without touching the loop.
            with handoff:
                if not abandoned:
                    cleanup = owned.pop_all()
        return observed, paths

    try:
        async with asyncio.timeout(PROBE_SECONDS):
            results, paths = await asyncio.to_thread(read)
        changes = paths.changes()
        yield {target: candidate for target, (candidate, selected) in results.items() if unchanged(selected, changes)}
    finally:
        with handoff:
            abandoned = True
        if cleanup is not None:
            # Removing kernel watches can block even on a nonblocking fd.
            asyncio.get_running_loop().run_in_executor(None, cleanup.close)


@dataclass(repr=False)
class Sample:
    binding: Binding
    reading: Reading | None
    error: Reason | None = None
    # Private retry notices belong to this reading (or the wait for a first
    # reading). Replacement, withdrawal and binding changes retire them together.
    unconfirmed: set[str] = field(default_factory=set)


@dataclass(eq=False, repr=False)
class Flight:
    binding: Binding
    deadline: float
    callers: set[Caller] = field(default_factory=set)
    pending: set[str] = field(default_factory=set)
    task: asyncio.Task[Outcome] = field(init=False)
    retired: asyncio.Future[None] | None = None
    invalidated: bool = False

    @property
    def exit_failed(self) -> bool:
        proof = self.retired
        return proof is not None and proof.done() and retirement_failure(proof) is not None


def display(source: QuotaSource, sample: Sample | None, now: float, token_hash: str) -> None:
    source.can_refresh = True
    source.needs_refresh = True
    source.reason = sample.error if sample else None
    if sample and sample.error is None and token_hash in sample.unconfirmed:
        source.reason = "failed"
    reading = sample.reading if sample else None
    if not reading:
        source.status = MeasurementStatus.unavailable if source.reason else MeasurementStatus.missing
        return
    source.sampled_at = reading.sampled_at
    source.windows = [w for w in reading.windows if w.reset_at is None or now < w.reset_at]
    expired = len(source.windows) < len(reading.windows)
    if not expired:
        source.ordinary_allowed = reading.ordinary_allowed
    if expired and not source.windows:
        source.status = MeasurementStatus.expired
    elif source.reason or now >= reading.sampled_at + 300:
        source.status = MeasurementStatus.stale
    else:
        source.needs_refresh = expired
        if source.windows or source.ordinary_allowed is not None:
            source.status = MeasurementStatus.partial if expired else MeasurementStatus.measured
        else:
            source.status = MeasurementStatus.missing
            source.reason = "not_provided"


class Quotas:
    """File workers return evidence. Only the service loop applies it."""

    def __init__(self, db: Database):
        self.db = db
        self.samples: dict[Target, Sample] = {}
        self.cooldown: dict[Target, float] = {}
        self.flights: dict[Target, Flight] = {}
        self._overlap: WeakValueDictionary[Target, Overlap] = WeakValueDictionary()
        self.closing = False

    def drain_blockers(self) -> tuple[str, ...]:
        return ("subscription probe",) if self.flights else ()

    def begin_shutdown(self) -> None:
        """Seal probe admission without cancelling an admitted refresh."""
        self.closing = True

    async def shutdown(self) -> None:
        self.begin_shutdown()
        tasks = [f.task for f in self.flights.values()]
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # Harness shutdown separately enforces every original exit proof.

    def _invalidate(self, target: Target) -> None:
        self.samples.pop(target, None)
        if flight := self.flights.get(target):
            flight.invalidated = True

    def _source(self, caller: Caller, target: Target, name: str | None,
                observation: Observation | None) -> tuple[QuotaSource, Binding | None]:
        source = QuotaSource(backend=target.backend, label=name, shared=target.owner is None)
        credential = target.credential
        if credential and codex_login.codex_login_manager.reads_blocked(credential):
            # No view of tentative auth.json. Keep the previous committed sample
            # for a possible rollback; check its publication again on the next read.
            if flight := self.flights.get(target):
                flight.invalidated = True
            return source, None
        if observation is None:
            return source, None
        binding = observation.binding
        if observation.api_key:
            source.reason = "api_key"
            source.status = MeasurementStatus.unsupported
        if (sample := self.samples.get(target)) and sample.binding != binding:
            self.samples.pop(target)
        if (flight := self.flights.get(target)) and flight.binding != binding:
            flight.invalidated = True
        if binding:
            display(source, self.samples.get(target), time(), caller.token_hash)
            source.retry_after = self._retry(target)
            # Project current capacity on GET. A POST receipt can belong to a
            # previous login with an indistinguishable display name.
            blocked = self._blocked(binding)
            source.busy = blocked == "busy"
            source.exit_failed = blocked == "exit_failed"
            if source.exit_failed:
                source.can_refresh = False
                source.retry_after = 0
        return source, binding

    async def _scope(self, caller: Caller) -> dict[Target, tuple[QuotaSource, Binding | None]] | None:
        access = await self.db.quota_credentials(caller.owner, caller.token_hash)
        if access is None:
            return None
        names: dict[Target, str | None] = {Target("codex"): None, Target("antigravity-cli"): None}
        inputs: dict[Target, tuple[bytes | None, bool]] = {target: (None, False) for target in names}
        for row in access.rows:
            target = Target("codex", caller.owner, row["id"])
            secret = row["secret_encrypted"]
            name = label(row["label"], "Subscription")
            if row["id"] in name or caller.owner in name:
                name = "Subscription"
            names[target] = name
            if not codex_login.codex_login_manager.reads_blocked(row["id"]):
                inputs[target] = (digest(secret) if secret else None, row["auth_type"] == "api_key")
        # Absence is authoritative only here, before any later publication.
        for target in self.samples.keys() | self.flights.keys():
            if target.owner == caller.owner and target not in names:
                self._invalidate(target)
        pending = {}
        for target in inputs:
            overlap = self._overlap.setdefault(target, Overlap())
            pending[target] = (overlap, overlap.latest)

        async with observe_files(inputs) as results:
            self.db.health.require_healthy()
            if not access.current():
                return None
            scope = {}
            for target, source_name in names.items():
                credential = target.credential
                if credential is not None and access.changed[credential].is_set():
                    continue
                result = None
                if target in results:
                    candidate = results[target]
                    overlap, initial = pending[target]
                    # A token rotation may keep the same subscription. Hide a
                    # disrupted read until a stable successor compares identities.
                    if overlap.latest is initial or overlap.latest == candidate:
                        overlap.latest = result = candidate
                scope[target] = self._source(caller, target, source_name, result)
            return scope

    async def snapshot(self, caller: Caller) -> QuotaSnapshot | None:
        scope = await self._scope(caller)
        if scope is None:
            return None
        return QuotaSnapshot(now=time(), sources=[source for source, _ in scope.values()])

    def _retry(self, target: Target) -> int:
        return max(0, math.ceil(self.cooldown.get(target, 0) - monotonic()))

    async def _eligible(self, flight: Flight) -> bool:
        checked: set[Caller] = set()
        # Closing prevents admission and joining. An existing flight still
        # checks the original callers and login before launch and publication.
        while not flight.invalidated and (remaining := flight.callers - checked):
            caller = remaining.pop()
            checked.add(caller)
            scope = await self._scope(caller)
            if (scope and caller in flight.callers and not flight.invalidated
                    and flight.binding.target in scope and scope[flight.binding.target][1] == flight.binding):
                return True
        return False

    async def _probe(self, flight: Flight) -> Outcome:
        binding = flight.binding
        target = binding.target

        async def authorize() -> None:
            if not await self._eligible(flight):
                flight.invalidated = True
                raise ValueError("Subscription unavailable")

        def track(proof: asyncio.Future[None]) -> None:
            flight.retired = proof
            if target.credential:
                codex_login.codex_login_manager.track_native_reader(target.credential, proof)

        def withdraw() -> None:
            # A negative identity check can withdraw only this flight's old
            # numbers. Publishing a new sample still needs fresh authorization.
            previous = self.samples.get(target)
            if self.flights.get(target) is flight and previous and previous.binding == binding:
                self.samples[target] = Sample(binding, None, "unverified")

        def timed_out() -> Outcome:
            # No time remains for publication. Let the next authorized view
            # flag the old numbers for retry without reviving withdrawn ones.
            previous = self.samples.get(target)
            if previous and previous.binding == binding and previous.reading is not None:
                self._warn_unconfirmed(flight, {caller.token_hash for caller in flight.callers})
            return "exit_failed" if flight.exit_failed else "failed"

        try:
            reading = await get_harness(target.backend).read_quota(
                binding.login, flight.deadline - asyncio.get_running_loop().time(), authorize, track, withdraw)
            sample = Sample(binding, reading)
        except (DatabaseBusy, sqlite3.Error):
            # Authorization failed before the OS launch. Let the account
            # route return its private 503 without recording a provider error.
            raise
        except ProbeExitError as error:
            return "exit_failed" if error.code == "exit_failed" else "busy"
        except Unverified:
            sample = Sample(binding, None, "unverified")
        except Exception:
            previous = self.samples.get(target)
            sample = Sample(binding, previous.reading if previous and previous.binding == binding else None, "failed")
        if asyncio.get_running_loop().time() >= flight.deadline:
            return timed_out()
        timer = asyncio.timeout_at(flight.deadline)
        try:
            async with timer:
                eligible = await self._eligible(flight)
        except TimeoutError:
            if not timer.expired():
                raise
            return timed_out()
        if eligible:
            self.samples[target] = sample
            if flight.exit_failed:
                return "exit_failed"
            return "failed" if sample.error else "complete"
        flight.invalidated = True
        return "failed"

    def _warn_unconfirmed(self, flight: Flight, recipients: set[str]) -> None:
        # Missing final authorization cannot change the shared reading or error.
        target = flight.binding.target
        if not recipients or flight.invalidated or self.flights.get(target) is not flight:
            return
        sample = self.samples.setdefault(target, Sample(flight.binding, None))
        if sample.binding == flight.binding and sample.error is None:
            sample.unconfirmed.update(recipients)

    def _completed(self, flight: Flight) -> None:
        # A pending receipt cannot be changed to a 503.
        error = None if flight.task.cancelled() else flight.task.exception()
        if error:
            self._warn_unconfirmed(flight, flight.pending)
        flight.pending.clear()
        flight.callers.clear()
        if flight.retired and not flight.retired.done():
            flight.retired.add_done_callback(lambda _: self._release(flight))
        else:
            self._release(flight)

    def _release(self, flight: Flight) -> None:
        if flight.retired and probe_exit_error((flight.retired,)):
            return
        if self.flights.get(flight.binding.target) is flight:
            del self.flights[flight.binding.target]

    def _blocked(self, binding: Binding) -> Outcome | None:
        target = binding.target
        if self.closing:
            return "busy"
        if flight := self.flights.get(target):
            if flight.exit_failed:
                return "exit_failed"
            if flight.binding != binding or flight.invalidated or flight.task.done():
                return "busy"
            return None
        try:
            get_harness(target.backend).require_quota_available(binding.login)
        except ProbeExitError as error:
            return "exit_failed" if error.code == "exit_failed" else "busy"
        if self._retry(target):
            return "cooldown"
        if len(self.flights) >= 2:
            return "exit_failed" if all(f.exit_failed for f in self.flights.values()) else "busy"
        return None

    def _admit(self, caller: Caller, binding: Binding) -> Flight | Outcome:
        target = binding.target
        if blocked := self._blocked(binding):
            return blocked
        if flight := self.flights.get(target):
            flight.callers.add(caller)
            return flight
        now = monotonic()
        self.cooldown = {key: end for key, end in self.cooldown.items() if end > now}
        self.cooldown[target] = now + 15
        flight = Flight(binding, asyncio.get_running_loop().time() + PROBE_SECONDS, {caller})
        self.flights[target] = flight
        flight.task = asyncio.create_task(self._probe(flight), name="subscription-quota")
        flight.task.add_done_callback(lambda _: self._completed(flight))
        return flight

    async def refresh(self, caller: Caller, mode: Mode) -> QuotaRefresh | None:
        scope = await self._scope(caller)
        if scope is None:
            return None
        selected: dict[Binding, Flight | Outcome] = {}
        for source, binding in sorted(scope.values(), key=lambda pair: not pair[0].needs_refresh):
            if binding and (source.needs_refresh or mode == "manual"):
                selected[binding] = self._admit(caller, binding)
        flights = [item for item in selected.values() if isinstance(item, Flight)]
        acknowledged = False
        try:
            # No admission refusal should wait for an unrelated provider.
            if flights and len(flights) == len(selected):
                await asyncio.wait([f.task for f in flights])
            current = await self._scope(caller)
            if current is None:
                return None
            operations = []
            pending = []
            for binding, item in selected.items():
                target = binding.target
                if target not in current or current[target][1] != binding:
                    continue
                if isinstance(item, Flight):
                    if item.invalidated or item.task.cancelled():
                        continue
                    status: Outcome = item.task.result() if item.task.done() else "pending"
                    if status == "pending":
                        pending.append(item)
                else:
                    status = item
                operations.append(QuotaOperation(status=status, retry_after=0 if status == "exit_failed" else self._retry(target)))
            for flight in pending:
                flight.pending.add(caller.token_hash)
            acknowledged = True
            return QuotaRefresh(operations=operations)
        finally:
            # Returning pending accepts the work. The producer keeps its
            # authorization candidates until publication, then drops them
            # even when the exit proof still occupies the slot.
            if not acknowledged:
                for flight in flights:
                    flight.callers.discard(caller)
