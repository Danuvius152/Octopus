"""Recurring prompts, owned by an agent.

One slice of the persistence layer. These were methods on a single 2,600-line
`Database` class; splitting them by domain (§3 A4) keeps each file about one
subject, while `Database` still presents them as one object so no call site
changed.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from ..knowledge import require_open
from ..models import ScheduleRunOutcome
from ..schedule_ai import interval_trigger, local_timezone, validate_run_at
from .agents import require_agent_not_deleting
from .base import DatabaseBase
from .transaction import Transaction

if TYPE_CHECKING:
    from ..knowledge import AdmittedRequest


class ScheduleChangedError(ValueError):
    """The definition changed after this edit was prepared."""


class ScheduleCancellationBusy(ValueError):
    """Storage did not grant the original Owner access for cancellation."""


class ScheduleOriginChanged(ScheduleChangedError):
    """A fire must prepare again against its current origin relationship."""


@dataclass(frozen=True)
class ScheduleFire:
    """An occurrence's identity, fixed before preparing its target."""

    schedule_id: str
    fire_id: str
    request_id: str
    delivery_id: str
    fired_at: str

    @classmethod
    def periodic(cls, schedule_id: str, fired_at: str) -> ScheduleFire:
        return cls._periodic_identity(schedule_id, uuid4().hex, uuid4().hex, fired_at)

    @classmethod
    def from_active(cls, row: dict[str, Any]) -> ScheduleFire | None:
        if row["active_fire_id"] is None:
            return None
        return cls._periodic_identity(row["id"], row["active_fire_id"], row["active_request_id"], row["active_fired_at"])

    @classmethod
    def _periodic_identity(cls, schedule_id: str, fire_id: str, request_id: str, fired_at: str) -> ScheduleFire:
        return cls(schedule_id, fire_id, request_id, periodic_schedule_delivery_id(schedule_id, fire_id), fired_at)

    @classmethod
    def once(cls, schedule_id: str, run_at: str) -> ScheduleFire:
        delivery_id = schedule_delivery_id(schedule_id, run_at)
        fire_id = uuid5(NAMESPACE_URL, f"octopus:fire:{delivery_id}").hex
        request_id = uuid5(NAMESPACE_URL, f"octopus:request:{delivery_id}").hex
        return cls(schedule_id, fire_id, request_id, delivery_id, datetime.now(UTC).isoformat())


class ScheduleFireOutstanding(ScheduleChangedError):
    """An earlier fire owns the schedule's active slot."""


class ScheduleAdmissionInterrupted(ScheduleChangedError):
    """The original Owner was cancelled before handing COMMIT to SQLite."""


class ScheduleFireDeletionPending(ValueError):
    """A surviving schedule still needs evidence from the original session."""


@dataclass(frozen=True)
class ScheduleAdmission:
    """The prepared definition and its synchronous pre-commit admission check."""

    fire: ScheduleFire
    definition: dict[str, Any]
    validate_admission: Callable[[], None]

    def matches_input(self, row: dict[str, Any]) -> bool:
        payload = row["payload"] or {}
        return (row["request_id"] == self.fire.request_id and payload.get("source") == "schedule"
                and payload.get("delivery_id") == self.fire.delivery_id)


def stored_run_at(run_at: str) -> datetime:
    """Legacy timestamps without an offset represent UTC in the runner."""
    when = datetime.fromisoformat(run_at)
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def schedule_delivery_id(schedule_id: str, run_at: str) -> str:
    return f"schedule:{schedule_id}:{run_at}"


def periodic_schedule_delivery_id(schedule_id: str, fire_id: str) -> str:
    return f"schedule:{schedule_id}:periodic:{fire_id}"


_EDITABLE_DEFINITION = frozenset({
    "name", "prompt", "interval_seconds", "cron", "run_at", "timezone", "recurrence_label",
    "enabled", "wiki_mode", "invalid_reason", "knowledge_context",
})
SCHEDULE_DEFINITION_FIELDS = tuple(sorted(_EDITABLE_DEFINITION | {"agent_id", "origin_session_id"}))
_SCHEDULE_COLUMNS = (
    "id", "agent_id", "name", "prompt", "interval_seconds", "cron", "timezone", "recurrence_label",
    "enabled", "created_at", "origin_session_id", "run_at", "wiki_mode", "invalid_reason", "knowledge_context",
    "active_fire_id", "active_request_id", "active_session_id", "active_fired_at",
    "last_completed_fire_id", "last_fired_at", "last_completed_at", "last_run_session_id", "last_run_outcome", "last_run_reason",
    "last_unknown_fire_id", "last_unknown_fired_at", "last_unknown_session_id",
)
_SESSION_LINKS = ("active_session", "last_run_session", "last_unknown_session")
_CLEAR_ACTIVE = "active_fire_id=NULL, active_request_id=NULL, active_session_id=NULL, active_fired_at=NULL"
_ACTIVE_IDENTITY = "WHERE id=? AND active_fire_id=? AND active_request_id=?"


def _schedule_row(row: tuple[Any, ...]) -> dict[str, Any]:
    schedule = dict(zip((*_SCHEDULE_COLUMNS, *(f"{link}_available" for link in _SESSION_LINKS)), row, strict=True))
    schedule["enabled"] = bool(schedule["enabled"])
    for link in _SESSION_LINKS:
        schedule[f"{link}_available"] = bool(schedule[f"{link}_available"])
    return schedule


class SchedulesMixin(DatabaseBase):

    @asynccontextmanager
    async def _definition_write(
        self, tx: Transaction, request: AdmittedRequest | None, *,
        run_at: str | None = None, timezone: str | None = None,
        check_interval: bool = False, interval_seconds: object = None,
    ) -> AsyncIterator[None]:
        """Keep requesting authority and timing representable at admission."""
        def validate() -> None:
            if check_interval:
                interval_trigger(interval_seconds, now=datetime.now(UTC), tz=timezone or local_timezone())
            if run_at is not None:
                validate_run_at(run_at, tz=timezone)

        require_open(request)
        validate()
        yield
        if run_at is not None or check_interval:
            # Cursor cleanup can wait too. The final domain decision is made
            # after it, immediately before the transaction issues COMMIT.
            await tx.finish()
            validate()
        require_open(request)

    async def save_schedule(
        self,
        schedule_id: str,
        agent_id: str,
        name: str,
        prompt: str,
        created_at: str,
        interval_seconds: int | None = None,
        cron: str | None = None,
        timezone: str | None = None,
        recurrence_label: str | None = None,
        enabled: bool = True,
        origin_session_id: str | None = None,
        run_at: str | None = None,
        wiki_mode: str | None = None,
        knowledge_context: str | None = None,
        request: AdmittedRequest | None = None,
        require_future: bool = False,
    ) -> None:
        """Persist a schedule. Recurrence is one of `interval_seconds`, `cron`
        (with `timezone`), or `run_at` (ISO datetime, fires once then auto-deletes).
        `origin_session_id`, when set, is the session the `/schedule` command was
        typed in — fires append into it instead of a throwaway session."""
        async with self.transaction(write=True) as tx:
            await require_agent_not_deleting(tx, agent_id)
            async with self._definition_write(
                tx, request, run_at=run_at if require_future else None, timezone=timezone,
                check_interval=interval_seconds is not None or not (cron or run_at), interval_seconds=interval_seconds,
            ):
                await tx.execute(
                    "INSERT INTO schedules (id, agent_id, origin_session_id, name, prompt, "
                    "interval_seconds, cron, timezone, recurrence_label, enabled, "
                    "created_at, run_at, wiki_mode, knowledge_context) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        schedule_id,
                        agent_id,
                        origin_session_id,
                        name,
                        prompt,
                        interval_seconds,
                        cron,
                        timezone,
                        recurrence_label,
                        int(enabled),
                        created_at,
                        run_at,
                        wiki_mode,
                        knowledge_context,
                    ),
                )

    async def get_schedule_definition(self, schedule_id: str, *, user_id: str | None = None) -> dict[str, Any] | None:
        """Return the current definition; registration belongs to the runner."""
        async with self.transaction(write=False) as tx:
            rows = await self._load_schedules(tx, user_id, schedule_id=schedule_id)
            return rows[0] if rows else None

    async def load_schedules(
        self, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Every schedule, or only the ones an account owns.

        `schedules` carries no `user_id` of its own: a schedule belongs to an
        agent, and the agent has the owner (multi-tenancy.md §5). Joining is
        therefore the definition, not an optimisation — a copy of the column
        here would be a second answer to the same question, free to disagree
        with the first.

        `user_id=None` is "no scoping asked for", which is what the scheduler
        wants: it fires everybody's jobs from one process.
        """
        async with self.transaction(write=False) as tx:
            return await self._load_schedules(tx, user_id)

    async def _load_schedules(
        self, tx: Transaction, user_id: str | None = None, *, schedule_id: str | None = None,
        active_session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        columns = [f"s.{field}" for field in _SCHEDULE_COLUMNS]
        columns.extend(
            f"EXISTS(SELECT 1 FROM sessions h JOIN agents owner ON owner.id=s.agent_id "
            f"WHERE h.id=s.{link}_id AND h.agent_id=s.agent_id AND h.user_id IS owner.user_id "
            "AND (h.fork_status IS NULL OR h.fork_status='ready'))"
            for link in _SESSION_LINKS
        )
        sql = "SELECT " + ", ".join(columns) + " FROM schedules s"
        params: list[Any] = []
        clauses = []
        if user_id is not None:
            sql += " JOIN agents a ON a.id = s.agent_id"
            clauses.append("a.user_id = ?")
            params.append(user_id)
        if schedule_id is not None:
            clauses.append("s.id = ?")
            params.append(schedule_id)
        if active_session_id is not None:
            clauses.append("s.active_session_id = ?")
            params.append(active_session_id)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        cursor = await tx.execute(sql, params)
        rows = await cursor.fetchall()
        return [_schedule_row(row) for row in rows]

    async def active_schedules_for_session(self, session_id: str) -> list[dict[str, Any]]:
        async with self.transaction(write=False) as tx:
            return await self._load_schedules(tx, active_session_id=session_id)

    async def settle_schedule_fire(
        self, fire: ScheduleFire, *, completed_at: str | None, outcome: ScheduleRunOutcome, reason: str | None = None,
    ) -> bool:
        """Publish a paired completion only while this original input owns the slot."""
        async with self.transaction(write=True) as tx:
            cursor = await tx.execute(
                "UPDATE schedules SET last_completed_fire_id=active_fire_id, last_fired_at=active_fired_at, "
                "last_completed_at=?, last_run_session_id=active_session_id, last_run_outcome=?, last_run_reason=?, "
                f"last_unknown_fire_id=NULL, last_unknown_fired_at=NULL, last_unknown_session_id=NULL, {_CLEAR_ACTIVE} "
                f"{_ACTIVE_IDENTITY}",
                (completed_at, outcome, reason, fire.schedule_id, fire.fire_id, fire.request_id),
            )
            return cursor.rowcount == 1

    async def release_unknown_schedule_fire(self, fire: ScheduleFire) -> bool:
        """Keep the last proven completion while recording this fire's unknown outcome."""
        async with self.transaction(write=True) as tx:
            cursor = await tx.execute(
                "UPDATE schedules SET last_unknown_fire_id=active_fire_id, last_unknown_fired_at=active_fired_at, "
                f"last_unknown_session_id=active_session_id, {_CLEAR_ACTIVE} {_ACTIVE_IDENTITY}",
                (fire.schedule_id, fire.fire_id, fire.request_id),
            )
            return cursor.rowcount == 1

    async def delete_schedule(self, schedule_id: str) -> None:
        async with self.transaction(write=True) as tx:
            await tx.execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))

    async def repoint_schedules_origin(
        self, old_session_id: str, new_session_id: str
    ) -> list[dict[str, Any]]:
        """Move every schedule anchored to `old_session_id` onto
        `new_session_id` (used when a session is archived and replaced — its
        schedules should keep appending into the live successor thread). Returns
        the affected schedule rows (post-update) and leaves registrations alone.
        No-op returning [] when nothing points at the old session."""
        async with self.transaction(write=True) as tx:
            cursor = await tx.execute(
                "SELECT id FROM schedules WHERE origin_session_id = ?",
                (old_session_id,),
            )
            affected = {row[0] for row in await cursor.fetchall()}
            if not affected:
                return []
            await tx.execute(
                "UPDATE schedules SET origin_session_id = ? WHERE origin_session_id = ?",
                (new_session_id, old_session_id),
            )
            return [r for r in await self._load_schedules(tx) if r["id"] in affected]

    async def update_schedule(self, schedule_id: str, *, expected: dict | None = None,
                              request: AdmittedRequest | None = None,
                              require_future: bool = False, **fields: Any) -> dict[str, Any] | None:
        async with self.transaction(write=True) as tx:
            updates = {k: v for k, v in fields.items() if k in _EDITABLE_DEFINITION}
            if not updates:
                return None
            if "enabled" in updates:
                updates["enabled"] = int(updates["enabled"])
                if updates["enabled"]:
                    target = await tx.fetch_one("SELECT agent_id FROM schedules WHERE id=?", (schedule_id,))
                    if target is not None:
                        await require_agent_not_deleting(tx, target[0])
            check_interval, interval_seconds, timezone = False, None, updates.get("timezone")
            if updates.keys() & {"interval_seconds", "cron", "run_at", "timezone"} or updates.get("enabled"):
                raw = await tx.fetch_one("SELECT interval_seconds,cron,run_at,timezone FROM schedules WHERE id=?", (schedule_id,))
                if raw is None:
                    if expected is not None:
                        raise ScheduleChangedError("Schedule changed during this edit; reload and retry")
                    return None
                effective = {**dict(zip(("interval_seconds", "cron", "run_at", "timezone"), raw, strict=True)), **updates}
                interval_seconds, timezone = effective["interval_seconds"], effective["timezone"]
                check_interval = interval_seconds is not None or not (effective["cron"] or effective["run_at"])
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            values = list(updates.values()) + [schedule_id]
            compare = {key: expected.get(key) for key in SCHEDULE_DEFINITION_FIELDS} if expected is not None else {}
            where = " AND ".join(f"{key} IS ?" for key in compare)
            values.extend(compare.values())
            async with self._definition_write(
                tx, request, run_at=updates.get("run_at") if require_future else None,
                timezone=timezone, check_interval=check_interval, interval_seconds=interval_seconds,
            ):
                updated = await tx.fetch_one(
                    f"UPDATE schedules SET {set_clause} WHERE id = ?" + (f" AND {where}" if where else "")
                    + " RETURNING id",
                    values,
                )
                if expected is not None and updated is None:
                    raise ScheduleChangedError("Schedule changed during this edit; reload and retry")
                rows = await self._load_schedules(tx, schedule_id=schedule_id) if updated is not None else []
            return rows[0] if rows else None
