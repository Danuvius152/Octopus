from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4
from zoneinfo import ZoneInfoNotFoundError

from apscheduler.executors.asyncio import AsyncIOExecutor
from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from .agent_configuration import AgentConfigurationError
from .credential_bindings import CredentialBindingError
from .db.applications import ApplicationDeleting
from .db.base import DatabaseBusy
from .knowledge import RequestingWorkClosedError, decode_context
from .schedule_ai import (
    ScheduleParseError,
    cron_trigger,
    interval_trigger,
    local_timezone,
    recurrence_label_for,
    stored_run_at,
)
from .schedule_targets import ScheduleTargetError, resolve_schedule_target
from .service_health import ServiceUnavailable
from .sessions.runtime_types import (
    AdmissionIntegrityError,
    PreviousWriterUnconfirmed,
    QuotaExceeded,
    SessionAdmissionBusy,
    SessionAdmissionClosed,
    SessionMailboxFull,
    SessionOwnerUnavailable,
)
from .sessions.schedule_fires import settle_original_fire
from .sessions.submission import TemporaryScheduleReceipt
from .submission_models import SubmissionConflict

if TYPE_CHECKING:
    from server.database import Database
    from server.knowledge import AdmittedRequest
    from server.session_manager import SessionManager
    from server.sessions.submission import SubmissionReceipt

from .db.schedules import (
    ScheduleCaller,
    ScheduleChangedError,
    ScheduleFire,
    ScheduleFireOutstanding,
    ScheduleNotFound,
    ScheduleOriginChanged,
    schedule_delivery_id,
)
from .monitor import Event as _MonEvent
from .monitor import record as _mon_record

logger = logging.getLogger(__name__)
_RETRY_DELAY = timedelta(seconds=5)
_MAX_DATE_RETRY = timedelta(minutes=5)
_CONTROL_REFUSALS = (ScheduleNotFound, ScheduleChangedError, RequestingWorkClosedError, ScheduleParseError)


@dataclass(frozen=True)
class _ScheduleTiming:
    run_at: str | None = None
    cron: str | None = None
    interval_seconds: int | None = None
    timezone: str | None = None

    @classmethod
    def capture(cls, row: dict) -> _ScheduleTiming:
        if row.get("run_at") is not None:
            return cls(run_at=row["run_at"])
        if row.get("cron"):
            return cls(cron=row["cron"], timezone=row.get("timezone") or "UTC")
        return cls(interval_seconds=row["interval_seconds"], timezone=row.get("timezone"))


@dataclass(eq=False)
class _ScheduleRegistration:
    schedule_id: str
    job_id: str
    timing: _ScheduleTiming
    agent_id: str
    retry_delay: timedelta = timedelta()
    admission_revoked: bool = False


class ScheduleRegistrationError(RuntimeError):
    """The definition write completed, but its trigger was not confirmed."""

    def __init__(self, schedule_id: str) -> None:
        self.schedule_id = schedule_id
        super().__init__(
            f"Schedule {schedule_id}: configuration may have been saved; registration is unconfirmed. "
            "Read this schedule's current state before making another change; do not repeat creation."
        )


class ScheduleRunner:
    def __init__(self, session_mgr: SessionManager, db: Database) -> None:
        self._executor = AsyncIOExecutor()
        self._scheduler = AsyncIOScheduler(executors={"default": self._executor})
        self._session_mgr = session_mgr
        self._db = db
        self._closing = False
        self._closing_event = asyncio.Event()
        self._registration_lock = asyncio.Lock()
        self._registrations: dict[str, _ScheduleRegistration] = {}
        # Keep the original audience until the pending indicator is published.
        # Recovered fires already appear in the initial schedule snapshot.
        self._unsettled_fires: dict[ScheduleFire, str | None] = {}
        self._control_tasks: set[asyncio.Task[dict | None]] = set()
        self._shutdown_controls: tuple[asyncio.Task[dict | None], ...] = ()
        self._shutdown_tasks: tuple[asyncio.Future, ...] | None = None
        self._session_mgr.set_schedule_runner(self)

    def next_run_at(self, schedule_id: str) -> str | None:
        """ISO timestamp of the next fire, straight from APScheduler's own
        trigger state — the only place that knows it for a cron in an
        arbitrary timezone. None without an armed and eligible registration."""
        try:
            registration = self._registrations.get(schedule_id)
            if registration is not None and registration.admission_revoked:
                return None
            job = self._scheduler.get_job(registration.job_id if registration is not None else schedule_id)
        except Exception:
            return None
        run_time = getattr(job, "next_run_time", None) if job else None
        return run_time.isoformat() if run_time else None

    def fire_reconciliation_pending(self, row: dict) -> bool:
        return row.get("active_fire_id") is not None and ScheduleFire.from_active(row) in self._unsettled_fires

    async def initialize(self, *, paused: bool = False) -> None:
        if self._closing:
            raise RuntimeError("ScheduleRunner is shutting down")
        for row in await self._db.load_schedules():
            if (fire := ScheduleFire.from_active(row)) is not None:
                try:
                    settled = await settle_original_fire(self._session_mgr, fire, row["active_session_id"])
                except DatabaseBusy:
                    settled = False
                if not settled:
                    self._unsettled_fires[fire] = None
            await self.reconcile(row["id"])
        self._scheduler.add_job(
            self._recheck_active_fires, IntervalTrigger(seconds=_RETRY_DELAY.total_seconds()),
            id="__schedule_fire_reconciliation__", replace_existing=True,
        )
        # Metrics retention, on the durable scheduler this class already owns
        # rather than a second timer or a cron entry (§9 G2). Daily at 04:00
        # local: cheap, and outside any plausible working hour.
        self._scheduler.add_job(
            self._prune_metrics,
            CronTrigger(hour=4, minute=0),
            id="__metrics_retention__",
            replace_existing=True,
        )
        self._scheduler.add_job(
            self._prune_wiki,
            CronTrigger(hour=4, minute=15),
            id="__wiki_text_retention__",
            replace_existing=True,
            max_instances=1,
        )
        if self._closing:
            raise RuntimeError("ScheduleRunner is shutting down")
        self._scheduler.start(paused=paused)

    def start(self) -> None:
        """Release due fires only after the service has recovered all owners."""
        if self._closing:
            raise RuntimeError("ScheduleRunner is shutting down")
        self._scheduler.resume()

    async def _prune_wiki(self):
        if self._closing:
            return
        from .wiki.cleanup import sweep

        await sweep()

    def _add_job(self, row: dict, *, retry_delay: timedelta = timedelta()) -> None:
        timing = _ScheduleTiming.capture(row)
        schedule_id = row["id"]
        # Periodic jobs share the instance limit across edits. Each date arm
        # gets its own executor slot even if its predecessor is still unwinding.
        job_id = f"{schedule_id}:date:{uuid4().hex}" if timing.run_at is not None else schedule_id
        registration = _ScheduleRegistration(schedule_id, job_id, timing, row["agent_id"], retry_delay)
        common = dict(id=job_id, args=[registration], replace_existing=True)
        if timing.run_at is not None:
            run_date = max(stored_run_at(timing.run_at), datetime.now(UTC) + retry_delay)
            self._scheduler.add_job(self._fire, DateTrigger(run_date=run_date), misfire_grace_time=None, **common)
        elif timing.cron is not None:
            # cron_trigger, not CronTrigger.from_crontab: crontab counts
            # day-of-week from Sunday and APScheduler from Monday.
            try:
                trigger = cron_trigger(timing.cron, timing.timezone or "UTC")
            except (ValueError, ZoneInfoNotFoundError) as exc:
                raise ScheduleParseError(f"Invalid stored cron: {exc}") from exc
            self._scheduler.add_job(self._fire, trigger, **common)
        else:
            trigger = interval_trigger(timing.interval_seconds, now=datetime.now(UTC), tz=timing.timezone or local_timezone())
            self._scheduler.add_job(self._fire, trigger, **common)
        self._registrations[schedule_id] = registration

    def _owns_registration(self, registration: _ScheduleRegistration) -> bool:
        return (not self._closing and not registration.admission_revoked
                and self._registrations.get(registration.schedule_id) is registration)

    def _forget_date(self, registration: _ScheduleRegistration) -> None:
        if self._owns_registration(registration):
            self._registrations.pop(registration.schedule_id)

    async def _fire(self, registration: _ScheduleRegistration) -> None:
        """Capture an occurrence before asynchronously preparing its admission."""
        if not self._owns_registration(registration):
            return
        if registration.timing.run_at is not None:
            await self._fire_date(registration, registration.timing.run_at)
            return
        fire = ScheduleFire.periodic(registration.schedule_id, datetime.now(UTC).isoformat())
        try:
            row = await self._capture_fire(registration)
        except (TimeoutError, ConnectionError, DatabaseBusy, ServiceUnavailable):
            logger.warning("Schedule %s: could not capture periodic fire", registration.schedule_id, exc_info=True)
            return
        if row is not None:
            await self._fire_periodic(registration, fire, row)

    async def _capture_fire(self, registration: _ScheduleRegistration) -> dict | None:
        row = await self._db.get_schedule_definition(registration.schedule_id)
        if (not self._owns_registration(registration) or row is None or not row["enabled"]
                or _ScheduleTiming.capture(row) != registration.timing):
            return None
        reason = await self._target_unavailable_reason(row)
        if reason is not None:
            logger.warning("Schedule %s suppressed: %s", registration.schedule_id, reason)
            async with self._registration_lock:
                if self._owns_registration(registration):
                    await self._register(registration.schedule_id)
            return None
        if not self._owns_registration(registration):
            return None
        return row

    async def _fire_date(self, registration: _ScheduleRegistration, run_at: str) -> None:
        schedule_id = registration.schedule_id
        delivery_id = schedule_delivery_id(schedule_id, run_at)
        while self._owns_registration(registration):
            try:
                row = await self._capture_fire(registration)
            except ServiceUnavailable:
                return
            except (TimeoutError, ConnectionError, DatabaseBusy):
                logger.info("Schedule %s: definition temporarily unreadable", schedule_id)
                await self._recover_date(registration, delivery_id)
                return
            if row is None:
                self._forget_date(registration)
                return
            context = decode_context(row.get("knowledge_context"))
            assert context is not None  # Validated with the captured target.
            try:
                _, receipt = await self._session_mgr.start_one_shot(
                    row, self._compose_prompt(row, row["prompt"]), context,
                    registration_open=lambda: self._owns_registration(registration),
                )
            except ScheduleOriginChanged:
                # Rebinding keeps this fire and its original registration.
                continue
            except ServiceUnavailable:
                return
            except (AgentConfigurationError, CredentialBindingError) as error:
                reason = "invalid Agent configuration" if isinstance(error, AgentConfigurationError) else "credential unavailable"
                logger.warning("Schedule %s: %s", schedule_id, reason)
                await self._recover_date(registration, delivery_id)
                return
            except (AdmissionIntegrityError, ApplicationDeleting, DatabaseBusy, PreviousWriterUnconfirmed,
                    ScheduleChangedError, QuotaExceeded, SessionAdmissionBusy, SessionAdmissionClosed,
                    SessionMailboxFull, SubmissionConflict) as error:
                logger.info("Schedule %s admission refused: %s", schedule_id, error)
                await self._recover_date(registration, delivery_id)
                return
            except (TimeoutError, ConnectionError, SessionOwnerUnavailable):
                logger.warning("Schedule %s: admission acknowledgment unconfirmed", schedule_id)
                await self._recover_date(registration, delivery_id, unconfirmed=True, user_id=context.origin.user_id)
                return
            if not receipt.accepted:
                await self._recover_date(registration, delivery_id)
                return
            await self._finish_date(registration, receipt, context.origin.user_id)
            return

    async def _finish_date(self, registration: _ScheduleRegistration, receipt: SubmissionReceipt, user_id: str | None) -> None:
        self._db.health.require_healthy()
        self._forget_date(registration)
        await self._notify_fire_change(user_id)
        if isinstance(receipt, TemporaryScheduleReceipt):
            await asyncio.shield(receipt.retirement)

    async def _original_admission(self, delivery_id: str) -> tuple[str, SubmissionReceipt] | None:
        existing = await self._session_mgr.source_receipt("schedule", delivery_id)
        if existing is not None:
            return existing
        await self._session_mgr.wait_for_schedule_admission(delivery_id)
        # COMMIT can land after the first read and before joining the Owner.
        return await self._session_mgr.source_receipt("schedule", delivery_id)

    async def _wait_for_retry_or_shutdown(self) -> None:
        try:
            await asyncio.wait_for(self._closing_event.wait(), timeout=_RETRY_DELAY.total_seconds())
        except TimeoutError:
            pass

    async def _recover_date(self, registration: _ScheduleRegistration, delivery_id: str, *, unconfirmed: bool = False,
                            user_id: str | None = None) -> None:
        """Keep the original date responsibility until it is settled or rearmed."""
        while not self._closing:
            try:
                self._db.health.require_healthy()
                if unconfirmed:
                    existing = await self._original_admission(delivery_id)
                    if existing is not None and existing[1].accepted:
                        await self._finish_date(registration, existing[1], user_id)
                        return
                if not self._owns_registration(registration):
                    return
                async with self._registration_lock:
                    if not self._owns_registration(registration) or self._scheduler.get_job(registration.job_id) is not None:
                        return
                    current = await self._db.get_schedule_definition(registration.schedule_id)
                    if (current is None or not current["enabled"]
                            or _ScheduleTiming.capture(current) != registration.timing
                            or await self._target_unavailable_reason(current) is not None
                            or await self._session_mgr.source_receipt("schedule", delivery_id) is not None):
                        break
                    # Control writes can commit while target and input are being
                    # observed. Install only against the last definition read.
                    if await self._db.get_schedule_definition(registration.schedule_id) != current:
                        continue
                    self._db.health.require_healthy()
                    if self._owns_registration(registration) and self._db.health.state != "stopping":
                        # The same date can see different refusals while a
                        # dependency stays unavailable. Keep one backoff.
                        delay = min(_MAX_DATE_RETRY, max(_RETRY_DELAY, registration.retry_delay * 2))
                        self._add_job(current, retry_delay=delay)
                    return
            except ServiceUnavailable:
                return
            except (TimeoutError, ConnectionError, DatabaseBusy):
                await self._wait_for_retry_or_shutdown()
        self._forget_date(registration)

    async def _fire_periodic(self, registration: _ScheduleRegistration, fire: ScheduleFire, row: dict) -> None:
        context = decode_context(row.get("knowledge_context"))
        assert context is not None  # Target validation checked this exact definition snapshot.
        try:
            session_id, receipt = await self._session_mgr.start_schedule_fire(
                fire, row, self._compose_prompt(row, row["prompt"]), context,
                registration_open=lambda: self._owns_registration(registration),
            )
        except ScheduleFireOutstanding:
            _mon_record(_MonEvent(kind="schedule_fire", agent_id=row["agent_id"], ok=False,
                                  error_code="overlap_skip", detail={"schedule_id": fire.schedule_id}))
            return
        except (ApplicationDeleting, DatabaseBusy, QuotaExceeded, SessionAdmissionBusy, SessionAdmissionClosed,
                SessionMailboxFull, ValueError) as error:
            logger.info("Schedule %s admission refused: %s", fire.schedule_id, error)
            return
        except ServiceUnavailable:
            return
        except (TimeoutError, ConnectionError, SessionOwnerUnavailable):
            logger.warning("Schedule %s: admission acknowledgment unconfirmed", fire.schedule_id)
            while not self._closing:
                try:
                    original = await self._original_admission(fire.delivery_id)
                except ServiceUnavailable:
                    return
                except (TimeoutError, ConnectionError, DatabaseBusy):
                    await self._wait_for_retry_or_shutdown()
                    continue
                if original is None or original[1].request_id != fire.request_id:
                    return
                session_id, receipt = original
                break
            else:
                return
        except Exception:
            logger.exception("Schedule %s admission failed", fire.schedule_id)
            return
        if not receipt.accepted:
            return
        _mon_record(_MonEvent(kind="schedule_fire", agent_id=row["agent_id"], ok=True,
                              detail={"schedule_id": fire.schedule_id, "fire_id": fire.fire_id}))
        settled_withdrawal = False
        try:
            self._db.health.require_healthy()
            await self._notify_fire_change(context.origin.user_id)
            if await receipt.wait_for_schedule_withdrawal_or_completion():
                settled_withdrawal = await self._settle_with_retry(fire, session_id, receipt)
                if settled_withdrawal:
                    await self._notify_fire_change(context.origin.user_id)
                    return
            await receipt.wait()
            execution = receipt.execution
            if execution is not None and execution.driver_state == "pending":
                try:
                    await execution.wait_driver()
                except asyncio.CancelledError:
                    task = asyncio.current_task()
                    if task is None or task.cancelling():
                        raise
                except Exception:
                    self._db.health.require_healthy()
            settled = await self._settle_with_retry(fire, session_id, receipt)
            if settled:
                await self._notify_fire_change(context.origin.user_id)
            else:
                self._unsettled_fires[fire] = context.origin.user_id
                try:
                    await self._refresh_unsettled_fire(fire)
                except DatabaseBusy:
                    # The sweep owns the next attempt. Sleeping here would
                    # occupy the periodic job's only executor slot.
                    return
        except ServiceUnavailable:
            return
        finally:
            # The SessionManager still owns temporary-session retirement.
            if isinstance(receipt, TemporaryScheduleReceipt) and not settled_withdrawal:
                await asyncio.shield(receipt.retirement)

    async def _settle_with_retry(self, fire: ScheduleFire, session_id: str, receipt: SubmissionReceipt) -> bool:
        while not self._closing:
            try:
                return await settle_original_fire(self._session_mgr, fire, session_id, receipt=receipt)
            except DatabaseBusy:
                await self._wait_for_retry_or_shutdown()
        return False

    async def _refresh_unsettled_fire(self, fire: ScheduleFire) -> dict | None:
        row = await self._db.get_schedule_definition(fire.schedule_id)
        if self._closing or fire not in self._unsettled_fires:
            return None
        if row is None or ScheduleFire.from_active(row) != fire:
            # Deletion or another writer already published the result.
            del self._unsettled_fires[fire]
            return None
        if (audience := self._unsettled_fires[fire]) is not None:
            # The first check and the sweep may overlap. Claim before yielding.
            self._unsettled_fires[fire] = None
            await self._notify_fire_change(audience)
        return row

    async def _recheck_active_fires(self) -> None:
        """Revisit unresolved slots even when their future triggers are disabled."""
        for fire in tuple(self._unsettled_fires):
            if self._closing:
                return
            try:
                row = await self._refresh_unsettled_fire(fire)
                if row is None:
                    continue
                session_id = row["active_session_id"]
                user_id = await self._db.get_session_owner(session_id)
                if await settle_original_fire(self._session_mgr, fire, session_id):
                    self._unsettled_fires.pop(fire, None)
                    if user_id is not None:
                        await self._notify_fire_change(user_id)
            except DatabaseBusy:
                continue
            except ServiceUnavailable:
                return

    async def _notify_fire_change(self, user_id: str | None) -> None:
        try:
            await self._session_mgr._broadcast({"type": "schedules_changed"}, user_id=user_id)
        except Exception:
            logger.debug("schedules_changed broadcast failed", exc_info=True)

    async def _prune_metrics(self) -> None:
        """Drop metrics past the retention window. Best-effort: a pruning
        failure must not disturb the schedules this runner exists to fire."""
        if self._closing:
            return
        from . import monitor as monitor_pkg

        store = monitor_pkg.monitor
        if store is None:
            return
        try:
            await store.prune()
        except Exception:
            logger.warning("metrics retention sweep failed", exc_info=True)

    @staticmethod
    def _compose_prompt(row: dict | None, prompt: str) -> str:
        """Mark scheduled input and require an autonomous report: no human is
        waiting to answer a follow-up question for this fire.
        """
        if not row:
            return prompt
        name = (row.get("name") or "").strip() or "Scheduled task"
        timing = recurrence_label_for(row)
        if row.get("cron") or row.get("run_at"):
            timing += f" ({row.get('timezone') or 'UTC'})"
        origin = row.get("origin_session_id")
        destination = f"conversation {origin} when live, otherwise a separate session" if origin else "a separate session"
        return (
            f"[scheduled:{name} — {timing}]\n"
            f"Configured destination: {destination}.\n"
            f"This turn was started by a schedule, not by the user. Do the "
            f"work and report the result; nobody is waiting to answer "
            f"questions.\n\n{prompt}"
        )

    async def _resolve_change_owner(
        self,
        *,
        caller: ScheduleCaller | None = None,
        request: AdmittedRequest | None = None,
        knowledge_context: str | None = None,
        agent_id: str | None = None,
    ) -> str | None:
        if caller is not None and caller.user_id is not None:
            return caller.user_id
        if request is not None and request.reference.user_id is not None:
            return request.reference.user_id
        if knowledge_context:
            context = decode_context(knowledge_context)
            if context is not None and context.origin.user_id is not None:
                return context.origin.user_id
        if agent_id:
            agent = await self._db.get_agent(agent_id)
            if agent is not None and agent.get("user_id") is not None:
                return agent["user_id"]
        return None

    async def create(self, schedule_id: str, **definition: Any) -> None:
        async def resolve_owner() -> str | None:
            return await self._resolve_change_owner(
                caller=definition.get("caller"),
                request=definition.get("request"),
                knowledge_context=definition.get("knowledge_context"),
                agent_id=definition.get("agent_id"),
            )

        await self._change(
            schedule_id,
            lambda: self._db.save_schedule(schedule_id=schedule_id, require_future=True, **definition),
            resolve_owner=resolve_owner,
        )

    async def update(self, existing: dict, updates: dict, *, request: AdmittedRequest | None = None,
                     caller: ScheduleCaller | None = None, require_future: bool = False) -> dict:
        async def resolve_owner() -> str | None:
            return await self._resolve_change_owner(
                caller=caller,
                request=request,
                knowledge_context=existing.get("knowledge_context"),
                agent_id=existing.get("agent_id"),
            )

        committed = await self._change(
            existing["id"],
            lambda: self._db.update_schedule(
                existing["id"], expected=existing, request=request, caller=caller, require_future=require_future, **updates,
            ),
            resolve_owner=resolve_owner,
        )
        return committed if committed is not None else existing

    async def delete(self, schedule_id: str, *, request: AdmittedRequest | None = None,
                     agent_id: str | None = None, caller: ScheduleCaller | None = None) -> None:
        owner_hint: dict[str, Any] | None = None

        async def delete_visible() -> None:
            nonlocal owner_hint
            expected = None
            if request is not None:
                expected = await self._db.get_schedule_definition(
                    schedule_id, user_id=request.reference.user_id, agent_id=agent_id,
                )
                if expected is None:
                    raise ScheduleNotFound
                owner_hint = expected
            elif caller is None:
                owner_hint = await self._db.get_schedule_definition(schedule_id, agent_id=agent_id)
            await self._db.delete_schedule(schedule_id, expected=expected, request=request, caller=caller)

        async def resolve_owner() -> str | None:
            if owner_hint is None and caller is None and request is None:
                return None
            return await self._resolve_change_owner(
                caller=caller,
                request=request,
                knowledge_context=owner_hint.get("knowledge_context") if owner_hint is not None else None,
                agent_id=owner_hint.get("agent_id") if owner_hint is not None else None,
            )

        await self._change(schedule_id, delete_visible, resolve_owner=resolve_owner)

    async def _change(
        self,
        schedule_id: str,
        write: Callable[[], Awaitable[dict | None]] | None = None,
        *,
        resolve_owner: Callable[[], Awaitable[str | None]] | None = None,
    ) -> dict | None:
        """Take ownership before the first DB/registration wait, until convergence.

        Each edit is a distinct operation. Cancelling a waiter cannot cancel an
        admitted definition write or lose the subsequent trigger update.
        """
        async def finish() -> dict | None:
            committed = None
            if write is not None:
                committed = await write()
                # Revoke fire admission as soon as the write is acknowledged.
                # Reconciliation still needs the old ID to confirm removal.
                registration = self._registrations.get(schedule_id)
                if registration is not None:
                    registration.admission_revoked = True
            try:
                async with self._registration_lock:
                    await self._register(schedule_id)
            except Exception as exc:
                raise ScheduleRegistrationError(schedule_id) from exc
            if write is not None:
                try:
                    owner_user_id = await resolve_owner() if resolve_owner is not None else None
                    if owner_user_id is not None or await self._db.count_users() == 0:
                        await self._notify_fire_change(owner_user_id)
                except Exception:
                    logger.debug("schedules_changed notification resolution failed", exc_info=True)
            return committed

        return await self._run_control(schedule_id, finish)

    async def _run_control(self, identity: str, finish: Callable[[], Coroutine[Any, Any, dict | None]]) -> dict | None:
        if self._closing:
            raise RuntimeError("ScheduleRunner is shutting down")
        task = asyncio.create_task(finish(), name=f"schedule-control-{identity}")
        self._control_tasks.add(task)

        def retired(original: asyncio.Task[dict | None]) -> None:
            if original.cancelled():
                logger.error("Owned schedule control cancelled identity=%s", identity)
            elif (error := original.exception()) is not None and not isinstance(error, _CONTROL_REFUSALS):
                logger.error("Schedule control failed identity=%s", identity, exc_info=error)
            self._control_tasks.discard(original)

        task.add_done_callback(retired)
        return await asyncio.shield(task)

    async def reconcile(self, schedule_id: str) -> None:
        """Rebuild only this identity's trigger from its current definition."""
        await self._change(schedule_id)

    async def _register(self, schedule_id: str, *, reopening_agent: str | None = None) -> None:
        # The DB definition is authoritative even when a later edit/deletion
        # overtook this operation. No SQL transaction spans target validation.
        while True:
            current = await self._db.get_schedule_definition(schedule_id)
            self._remove_job(schedule_id)
            if current is None or not current["enabled"]:
                return
            reason = await self._target_unavailable_reason(current, reopening_agent=reopening_agent)
            if reason is None and current.get("run_at") is not None:
                try:
                    stored_run_at(current["run_at"])
                except (OverflowError, ValueError):
                    reason = "invalid_run_at"
            if reason is None:
                try:
                    self._add_job(current)
                except ScheduleParseError as exc:
                    reason = f"invalid_recurrence: {exc}"
                else:
                    return
            if reason == "agent_archived":
                return
            try:
                # Definitions can be edited outside the registration lock.
                # An old observation cannot disable the replacement definition.
                await self._db.update_schedule(
                    schedule_id, expected=current, enabled=False, invalid_reason=reason,
                )
            except ScheduleChangedError:
                continue
            logger.warning("Schedule %s disabled: %s", schedule_id, reason)
            return

    def _remove_job(self, schedule_id: str) -> None:
        registration = self._registrations.get(schedule_id)
        if registration is None:
            return
        try:
            self._scheduler.remove_job(registration.job_id)
        except JobLookupError:
            # No job registered — a disabled schedule never had one, and
            # removing twice is how delete-after-disable arrives here.
            pass
        self._registrations.pop(schedule_id)

    async def _target_unavailable_reason(self, row: dict, *, reopening_agent: str | None = None) -> str | None:
        """Observe this fire's target without mutating current registration."""
        try:
            agent = await resolve_schedule_target(
                self._db, row["agent_id"], row.get("origin_session_id"),
                allow_missing_origin=True,
            )
            context = decode_context(row.get("knowledge_context"))
            if context is None:
                raise ScheduleTargetError("knowledge_contract_missing", "Schedule needs explicit human authorization")
            if context.origin.user_id != agent.get("user_id"):
                raise ScheduleTargetError("knowledge_owner_mismatch", "Schedule knowledge belongs to another account")
        except ScheduleTargetError as exc:
            return exc.reason
        # A pending hard deletion closes creation at the SessionManager. An
        # unconsumed date can still rearm and periodic jobs keep their cadence.
        if row["agent_id"] != reopening_agent and row["agent_id"] in self._session_mgr._closed_agents:
            return "agent_archived"
        return None

    async def remove_deleted_agent_schedules(self, agent_id: str) -> None:
        """Remove triggers after SQLite has cascaded their definitions."""
        async with self._registration_lock:
            for schedule_id, registration in tuple(self._registrations.items()):
                if registration.agent_id == agent_id:
                    self._remove_job(schedule_id)

    async def _reconcile_agent(self, agent_id: str) -> None:
        for schedule_id in await self._db.schedule_ids_for_agent(agent_id):
            await self.reconcile(schedule_id)

    async def suspend_agent(self, agent_id: str) -> None:
        try:
            await self._reconcile_agent(agent_id)
        except ScheduleRegistrationError as error:
            # This control only reconciles existing definitions. The Agent
            # transition can undo a partial suspension after lock contention.
            if isinstance(error.__cause__, DatabaseBusy):
                raise error.__cause__
            raise

    async def resume_after_archive_refusal(self, agent_id: str, reopen: Callable[[], None]) -> None:
        """Rebuild current triggers behind the original Agent admission fence."""
        # Shutdown retires in-memory registrations. Keep admission closed and
        # leave the enabled definitions for initialize() on the next start.
        if self._closing:
            return

        async def finish() -> None:
            while not self._closing:
                try:
                    async with self._registration_lock:
                        for schedule_id in await self._db.schedule_ids_for_agent(agent_id):
                            if self._closing:
                                return
                            await self._register(schedule_id, reopening_agent=agent_id)
                        if not self._closing:
                            reopen()
                        return
                except DatabaseBusy:
                    self._db.health.require_healthy()
                    await asyncio.sleep(.05)

        await self._run_control(f"reopen-{agent_id}", finish)

    async def restore_agent(self, agent_id: str) -> None:
        await self._reconcile_agent(agent_id)

    def drain_blockers(self) -> tuple[str, ...]:
        callbacks = (*getattr(self._executor, "_pending_futures", ()), *(self._shutdown_tasks or ()))
        controls = tuple(task.get_name() for task in self._control_tasks if not task.done())
        if self._registration_lock.locked() or any(not task.done() for task in callbacks):
            return (*controls, "registration or dispatched callback")
        return controls

    def begin_shutdown(self) -> None:
        """Close admission/fires while admitted controls keep their scheduler."""
        if self._closing:
            return
        self._closing = True
        self._closing_event.set()
        self._shutdown_controls = tuple(self._control_tasks)
        self._shutdown_tasks = tuple(getattr(self._executor, "_pending_futures", ()))
        if self._scheduler.running:
            self._scheduler.pause()

    async def shutdown(self, *, timeout: float = 5.0) -> None:
        """Join controls and callbacks within one bound; keep uncertain owners."""
        self.begin_shutdown()
        deadline = asyncio.get_running_loop().time() + timeout
        errors: list[Exception] = []
        if self._shutdown_controls:
            controls_done, controls_pending = await asyncio.wait(
                self._shutdown_controls, timeout=max(0, deadline - asyncio.get_running_loop().time()),
            )
            if controls_pending:
                raise TimeoutError(f"scheduler control retirement unconfirmed: {', '.join(task.get_name() for task in controls_pending)}")
            for task in controls_done:
                if task.cancelled():
                    raise RuntimeError(f"scheduler control was cancelled: {task.get_name()}")
                if isinstance(error := task.exception(), Exception) and not isinstance(error, _CONTROL_REFUSALS):
                    errors.append(error)
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)
        # APScheduler's posted shutdown also retires its timer and job stores.
        await asyncio.sleep(0)
        tasks = self._shutdown_tasks or ()
        callbacks_done, callbacks_pending = await asyncio.wait(
            tasks, timeout=max(0, deadline - asyncio.get_running_loop().time()),
        ) if tasks else (set(), set())
        if callbacks_pending:
            raise TimeoutError(f"scheduler shutdown retirement unconfirmed: {len(callbacks_pending)} callback(s)")
        for callback in callbacks_done:
            if callback.cancelled():
                continue
            # run_coroutine_job converts callback failures into job events.
            for event in callback.result():
                error = getattr(event, "exception", None)
                if isinstance(error, Exception):
                    errors.append(error)
        if errors:
            raise ExceptionGroup("scheduler callback cleanup failed", errors)
        self._registrations.clear()
