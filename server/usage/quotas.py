"""Current subscription readings, separate from historical usage."""

import asyncio
import math
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic, time
from typing import Literal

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


@dataclass(frozen=True, repr=False)
class Binding:
    target: Target
    login: Login
    publication: bytes | None


@dataclass(repr=False)
class Sample:
    binding: Binding
    reading: Reading | None
    error: Reason | None = None


@dataclass(frozen=True, repr=False)
class Unconfirmed:
    binding: Binding
    recipients: frozenset[str]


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


def display(source: QuotaSource, sample: Sample | None, now: float, unconfirmed: bool) -> None:
    source.can_refresh = True
    source.needs_refresh = True
    source.reason = sample.error if sample else None
    if unconfirmed:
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
    """One event-loop owner per service. Only grant reads and probes yield."""

    def __init__(self, db: Database):
        self.db = db
        self.samples: dict[Target, Sample] = {}
        self.unconfirmed: dict[Target, Unconfirmed] = {}
        self.cooldown: dict[Target, float] = {}
        self.flights: dict[Target, Flight] = {}
        self.closing = False

    def drain_blockers(self) -> tuple[str, ...]:
        return ("subscription probe",) if self.flights else ()

    async def shutdown(self) -> None:
        self.closing = True
        tasks = [f.task for f in self.flights.values()]
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # Harness shutdown separately enforces every original exit proof.

    def _invalidate(self, target: Target) -> None:
        self.samples.pop(target, None)
        self.unconfirmed.pop(target, None)
        if flight := self.flights.get(target):
            flight.invalidated = True

    def _source(self, caller: Caller, target: Target, name: str | None = None, publication: bytes | None = None,
                api_key: bool = False) -> tuple[QuotaSource, Binding | None]:
        source = QuotaSource(backend=target.backend, label=name, shared=target.owner is None)
        credential = target.credential
        if credential and codex_login.codex_login_manager.reads_blocked(credential):
            # No view of tentative auth.json. Keep the previous committed sample
            # for a possible rollback; check its publication again on the next read.
            if flight := self.flights.get(target):
                flight.invalidated = True
            return source, None
        binding = None
        try:
            if credential is not None and (not credential or not publication):
                raise Unverified
            home = Path(codex_login.codex_home_for(credential)) if credential else None
            login = None if api_key else resolve(target.backend, home)
            if login is None:
                source.reason = "api_key"
                source.status = MeasurementStatus.unsupported
            else:
                binding = Binding(target, login, publication)
        except (OSError, ValueError, AttributeError, TypeError, RuntimeError):
            pass
        if (sample := self.samples.get(target)) and sample.binding != binding:
            self.samples.pop(target)
        notice = self.unconfirmed.get(target)
        if notice and notice.binding != binding:
            self.unconfirmed.pop(target)
            notice = None
        if (flight := self.flights.get(target)) and flight.binding != binding:
            flight.invalidated = True
        if binding:
            display(source, self.samples.get(target), time(), notice is not None and caller.token_hash in notice.recipients)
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
        rows = await self.db.quota_credentials(caller.owner, caller.token_hash)
        if rows is None:
            return None
        targets = (Target("codex"), Target("antigravity-cli"))
        scope = {target: self._source(caller, target) for target in targets}
        for row in rows:
            target = Target("codex", caller.owner, row["id"])
            secret = row["secret_encrypted"]
            name = label(row["label"], "Subscription")
            if row["id"] in name or caller.owner in name:
                name = "Subscription"
            scope[target] = self._source(caller, target, name,
                                         digest(secret) if secret else None, row["auth_type"] == "api_key")
        for target in self.samples.keys() | self.flights.keys() | self.unconfirmed.keys():
            if target.owner == caller.owner and target not in scope:
                self._invalidate(target)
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
        while not flight.invalidated and not self.closing and (remaining := flight.callers - checked):
            caller = remaining.pop()
            checked.add(caller)
            scope = await self._scope(caller)
            if (scope and caller in flight.callers and not flight.invalidated and not self.closing
                    and flight.binding.target in scope and scope[flight.binding.target][1] == flight.binding):
                return True
        return False

    async def _probe(self, flight: Flight) -> Outcome:
        binding = flight.binding
        target = binding.target

        async def authorize() -> None:
            if not await self._eligible(flight):
                raise ValueError("Subscription unavailable")

        def track(proof: asyncio.Future[None]) -> None:
            flight.retired = proof
            if target.credential:
                codex_login.codex_login_manager.track_catalog_read(target.credential, proof)

        try:
            reading = await get_harness(target.backend).read_quota(
                binding.login, flight.deadline - asyncio.get_running_loop().time(), authorize, track)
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
        if await self._eligible(flight):
            self.unconfirmed.pop(target, None)
            self.samples[target] = sample
            if flight.exit_failed:
                return "exit_failed"
            return "failed" if sample.error else "complete"
        return "failed"

    def _completed(self, flight: Flight) -> None:
        # A pending receipt cannot be changed to a 503. Keep only its
        # audience and binding for the next authorized read, never a result
        # from the unconfirmed probe or an error on the shared sample.
        error = None if flight.task.cancelled() else flight.task.exception()
        if error and flight.pending and not flight.invalidated:
            self.unconfirmed[flight.binding.target] = Unconfirmed(flight.binding, frozenset(flight.pending))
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
