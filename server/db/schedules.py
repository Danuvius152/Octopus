"""Recurring prompts, owned by an agent.

One slice of the persistence layer. These were methods on a single 2,600-line
`Database` class; splitting them by domain (§3 A4) keeps each file about one
subject, while `Database` still presents them as one object so no call site
changed.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from ..credential_use import CredentialUse
from ..knowledge import require_open
from ..mcp_identity import McpScope, scope_is_live, session_tool_is_current
from ..models import ScheduleRunOutcome
from ..schedule_ai import interval_trigger, local_timezone, validate_run_at
from .agents import require_agent_not_deleting
from .base import DatabaseBase
from .forks import published_session
from .transaction import Transaction

if TYPE_CHECKING:
    from ..database import Database
    from ..knowledge import AdmittedRequest


class ScheduleChangedError(ValueError):
    """The definition changed after this edit was prepared."""


class ScheduleNotFound(Exception):
    """The requested schedule was not visible at the initial lookup."""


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
    credential_id: str | None = None
    credential_use: CredentialUse | None = field(default=None, repr=False)

    def matches_input(self, row: dict[str, Any]) -> bool:
        payload = row["payload"] or {}
        return (row["request_id"] == self.fire.request_id and payload.get("source") == "schedule"
                and payload.get("delivery_id") == self.fire.delivery_id)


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


async def _read_for_edit(tx: Transaction, schedule_id: str, expected: dict | None) -> dict | None:
    """BEGIN IMMEDIATE keeps this comparison valid through the write."""
    row = await tx.fetch_one(
        f"SELECT {','.join(SCHEDULE_DEFINITION_FIELDS)} FROM schedules WHERE id=?", (schedule_id,),
    )
    current = dict(zip(SCHEDULE_DEFINITION_FIELDS, row, strict=True)) if row is not None else None
    if expected is not None and (current is None or any(current[k] != expected[k] for k in current)):
        raise ScheduleChangedError("Schedule changed during this edit; reload and retry")
    return current


@dataclass(frozen=True)
class ScheduleCaller:
    """The authenticated account or original runtime, never part of a saved definition."""

    db: Database
    user_id: str
    agent_id: str | None
    scope: McpScope | None
    token_hash: str | None
    tool: str | None = None

    def check_live(self) -> None:
        if self.scope is not None and (
            not scope_is_live(self.scope)
            or self.tool is not None and not session_tool_is_current(self.scope, "schedule", self.tool)
        ):
            raise ScheduleChangedError("The requesting run is no longer active")


@dataclass
class _DefinitionGuard:
    """Lock ownership with the definition, then check volatile grants and timing at COMMIT."""

    request: AdmittedRequest | None
    caller: ScheduleCaller | None
    grant: Callable[[], dict | None] | None = None
    run_at: str | None = None
    timezone: str | None = None
    check_interval: bool = False
    interval_seconds: object = None

    async def authorize(self, tx: Transaction, agent_id: str, origin: str | None = None, *,
                        creating: bool = False, enabling: bool = False) -> None:
        caller = self.caller
        if caller is None:
            return  # Internal scheduler operations have no REST caller.
        self.grant = await caller.db.viewer_run_grant_in(tx, caller.user_id, caller.token_hash)
        agent = await tx.fetch_one("SELECT archived FROM agents WHERE id=? AND user_id=?", (agent_id, caller.user_id))
        if (agent is None or (caller.agent_id is not None and agent_id != caller.agent_id)
                or ((creating or enabling) and agent[0])):
            raise ScheduleChangedError("Schedule agent is no longer available")
        # The caller must still exist. Only an existing plan may fall back
        # to a fresh conversation when its original destination is gone.
        source = caller.scope.session_id if caller.scope is not None else None
        for session_id in {source, origin} - {None}:
            target = await tx.fetch_one(
                f"SELECT user_id, agent_id FROM sessions WHERE id=? AND {published_session()}", (session_id,),
            )
            if target is None and session_id != source and not creating:
                continue
            if target is None or tuple(target) != (caller.user_id, agent_id):
                raise ScheduleChangedError("Schedule target changed")

    def validate(self) -> None:
        require_open(self.request)
        if self.caller is not None:
            self.caller.check_live()
            if self.grant is None or self.grant() is None:
                raise ScheduleChangedError("Schedule authorization expired")
        if self.check_interval:
            interval_trigger(self.interval_seconds, now=datetime.now(UTC), tz=self.timezone or local_timezone())
        if self.run_at is not None:
            validate_run_at(self.run_at, tz=self.timezone)


class SchedulesMixin(DatabaseBase):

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
        caller: ScheduleCaller | None = None,
        require_future: bool = False,
    ) -> None:
        """Persist a schedule. Recurrence is one of `interval_seconds`, `cron`
        (with `timezone`), or `run_at` (ISO datetime, fires once then auto-deletes).
        `origin_session_id`, when set, is the session the `/schedule` command was
        typed in — fires append into it instead of a throwaway session."""
        guard = _DefinitionGuard(
            request, caller, run_at=run_at if require_future else None, timezone=timezone,
            check_interval=interval_seconds is not None or not (cron or run_at), interval_seconds=interval_seconds,
        )
        async with self.transaction(write=True, before_commit=guard.validate) as tx:
            await require_agent_not_deleting(tx, agent_id)
            await guard.authorize(tx, agent_id, origin_session_id, creating=True)
            guard.validate()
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

    async def get_schedule_definition(
        self, schedule_id: str, *, user_id: str | None = None, agent_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the current definition; registration belongs to the runner."""
        async with self.transaction(write=False) as tx:
            rows = await self._load_schedules(tx, user_id, schedule_id=schedule_id, agent_id=agent_id)
            return rows[0] if rows else None

    async def schedule_ids_for_agent(self, agent_id: str) -> list[str]:
        async with self.transaction(write=False) as tx:
            cursor = await tx.execute("SELECT id FROM schedules WHERE agent_id = ?", (agent_id,))
            return [row[0] for row in await cursor.fetchall()]

    async def load_schedules(
        self, user_id: str | None = None, *, agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Definitions for the selected account and/or agent, or all on startup.

        `schedules` carries no `user_id` of its own: a schedule belongs to an
        agent, and the agent has the owner (multi-tenancy.md §5). Joining is
        therefore the definition, not an optimisation — a copy of the column
        here would be a second answer to the same question, free to disagree
        with the first.

        `user_id=None` is "no scoping asked for", which is what the scheduler
        wants: it fires everybody's jobs from one process.
        """
        async with self.transaction(write=False) as tx:
            return await self._load_schedules(tx, user_id, agent_id=agent_id)

    async def _load_schedules(
        self, tx: Transaction, user_id: str | None = None, *, schedule_id: str | None = None,
        active_session_id: str | None = None, agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        columns = [f"s.{field}" for field in _SCHEDULE_COLUMNS]
        columns.extend(
            f"EXISTS(SELECT 1 FROM sessions h JOIN agents owner ON owner.id=s.agent_id "
            f"WHERE h.id=s.{link}_id AND h.agent_id=s.agent_id AND h.user_id IS owner.user_id "
            f"AND {published_session('h')})"
            for link in _SESSION_LINKS
        )
        sql = "SELECT " + ", ".join(columns) + " FROM schedules s"
        params: list[Any] = []
        clauses = []
        if user_id is not None:
            sql += " JOIN agents a ON a.id = s.agent_id"
            clauses.append("a.user_id = ?")
            params.append(user_id)
        if agent_id is not None:
            clauses.append("s.agent_id = ?")
            params.append(agent_id)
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

    async def delete_schedule(self, schedule_id: str, *, expected: dict | None = None,
                              request: AdmittedRequest | None = None, caller: ScheduleCaller | None = None) -> None:
        guard = _DefinitionGuard(request, caller)
        async with self.transaction(write=True, before_commit=guard.validate) as tx:
            require_open(request)
            if expected is not None:
                await _read_for_edit(tx, schedule_id, expected)
                await guard.authorize(tx, expected["agent_id"])
            elif caller is not None:
                row = await tx.fetch_one("SELECT agent_id FROM schedules WHERE id = ?", (schedule_id,))
                if row is None:
                    raise ScheduleNotFound(f"Schedule {schedule_id!r} not found")
                await guard.authorize(tx, row[0])
            guard.validate()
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
                              caller: ScheduleCaller | None = None,
                              require_future: bool = False, **fields: Any) -> dict[str, Any] | None:
        updates = {k: v for k, v in fields.items() if k in _EDITABLE_DEFINITION}
        if not updates:
            return None
        guard = _DefinitionGuard(request, caller, run_at=updates.get("run_at") if require_future else None)
        async with self.transaction(write=True, before_commit=guard.validate) as tx:
            require_open(request)
            current = await _read_for_edit(tx, schedule_id, expected)
            if current is None:
                return None
            # A paused definition can retain an invalid destination for repair.
            # Any edit leaving it runnable must still authorize that destination.
            origin = current["origin_session_id"] if updates.get("enabled", current["enabled"]) else None
            await guard.authorize(tx, current["agent_id"], origin, enabling=bool(updates.get("enabled")))
            if "enabled" in updates:
                updates["enabled"] = int(updates["enabled"])
                if updates["enabled"]:
                    await require_agent_not_deleting(tx, current["agent_id"])
            if updates.keys() & {"interval_seconds", "cron", "run_at", "timezone"} or updates.get("enabled"):
                effective = {**current, **updates}
                guard.timezone = effective["timezone"]
                guard.interval_seconds = effective["interval_seconds"]
                guard.check_interval = guard.interval_seconds is not None or not (effective["cron"] or effective["run_at"])
            guard.validate()
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            await tx.execute(f"UPDATE schedules SET {set_clause} WHERE id = ?", [*updates.values(), schedule_id])
            rows = await self._load_schedules(tx, schedule_id=schedule_id)
            return rows[0]
