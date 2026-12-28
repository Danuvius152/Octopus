"""Applications — the agent-built web apps.

One slice of the persistence layer. These were methods on a single 2,600-line
`Database` class; splitting them by domain (§3 A4) keeps each file about one
subject, while `Database` still presents them as one object so no call site
changed.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from ..app_writers import EXIT_MESSAGE
from ..application_resources import BuildDirectory, BuildRefused
from ..models import TurnOutcome
from ..runtime_record_reads import FACT_COLUMNS, saved_terminal_outcome
from ..session_operations import decode_payload
from .base import DatabaseBase, DatabaseLockAdmission
from .transaction import Transaction
from .users import owner_is_available

if TYPE_CHECKING:
    from ..sessions.submission import RequestCompletion


_MESSAGE_INPUT = "COALESCE(json_extract(i.payload,'$.operation.kind'),'message')='message'"
_INPUT_TERMINAL = (
    "m.session_id=i.session_id AND m.terminal_request_id=COALESCE(i.execution_owner,i.request_id) "
    "AND (i.execution_owner IS NULL OR i.execution_owner=i.request_id OR i.delivery_state<>'none')"
)
_BUILD_TERMINAL = (f"SELECT {FACT_COLUMNS},m.cost,s.backend FROM messages m JOIN sessions s ON s.id=m.session_id "
                   "WHERE m.session_id=? AND m.type='result' AND m.terminal_request_id=")
_UNKNOWN_LATEST_BUILD: dict[str, Any] = {"state": "unknown", "request_id": None, "error": None}
_REQUEUED_STEER_REASONS = frozenset({"steer_requeued", "steer_pending_limit", "steer_retention_limit"})
_UNCONFIRMED_REASON_MESSAGES = {
    "service_restart_execution_unknown": "The service restarted after execution may have begun.",
    "steer_delivery_unknown": "Delivery to the active model was not confirmed.",
    "input_acceptance_unknown": "Acceptance by the runtime was not confirmed.",
}
_PRE_EXECUTION_WITHDRAWAL_REASONS = frozenset({
    "withdrawn", "deleted", "shutdown", "account_unavailable", "agent_unavailable",
    "steer_not_sent", "native_input_rejected", "expired", "cancelled",
})


@dataclass(frozen=True)
class _BuildCandidate:
    request_id: str
    execution_state: str
    delivery_state: str
    reason_code: str | None
    native_inputs: list[Any]

    @property
    def can_use_terminal(self) -> bool:
        unsent = self.delivery_state == "none" and (bool(self.native_inputs) or self.execution_state == "withdrawn")
        return self.delivery_state != "unknown" and not unsent


def _parse_json_dict(raw: str | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _parse_native_inputs(raw: str | None) -> list[Any] | None:
    if raw is None:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    return value if isinstance(value, list) else None


def _build_candidate(row: tuple[Any, ...]) -> _BuildCandidate | None:
    """An ambiguous latest row must hide older successes."""
    _, request_id, receipt_raw, payload_raw, state, delivery, reason, native_raw = row
    receipt = _parse_json_dict(receipt_raw)
    payload = _parse_json_dict(payload_raw)
    native = _parse_native_inputs(native_raw)
    if not isinstance(request_id, str) or not request_id or not receipt or payload is None or native is None:
        return None
    if "accepted" not in receipt:
        if receipt.get("disposition") not in ("accepted", "duplicate", "steered"):
            return None
    elif receipt["accepted"] is not True:
        return None
    try:
        decoded = decode_payload(payload)
    except (KeyError, TypeError, ValueError):
        return None
    if decoded["operation"]["kind"] != "message":
        return None
    return _BuildCandidate(request_id, state, delivery, reason, native)


async def _has_active_build_input(
    tx: Transaction, sid: str, ended_inputs: tuple[str, ...] = (),
    diagnostic_request: str | None = None, unavailable_execution: str | None = None,
) -> bool:
    active = await tx.fetch_one(
        "SELECT 1 FROM client_submissions i LEFT JOIN messages m ON " + _INPUT_TERMINAL +
        " WHERE i.session_id=? AND " + _MESSAGE_INPUT +
        " AND i.execution_state IN ('pending','running') AND m.terminal_request_id IS NULL "
        "AND i.request_id NOT IN (SELECT value FROM json_each(?)) "
        "AND i.request_id IS NOT ? "
        "AND NOT (? IS NOT NULL AND i.execution_owner IS ? AND i.delivery_state<>'none') LIMIT 1",
        (sid, json.dumps(ended_inputs), diagnostic_request, unavailable_execution, unavailable_execution),
    )
    return active is not None


async def _latest_independent_build_requests(
    tx: Transaction, session_ids: Iterable[str],
) -> dict[str, tuple[Literal["select", "suspicious"], _BuildCandidate | None]]:
    """Sort only indexed rowids per session. Stop fetching payloads at the first
    independent or ambiguous input, even after a long tail of carried inputs.
    """
    ids = list(dict.fromkeys(sid for sid in session_ids if sid))
    if not ids:
        return {}
    rows = await tx.fetch_all(
        """
        SELECT s.value, i.request_id, i.receipt, i.payload, i.execution_state,
               i.delivery_state, i.reason_code, i.native_inputs
        FROM json_each(:sessions) s CROSS JOIN client_submissions i
        WHERE i.rowid = (
            SELECT c.rowid FROM (
                SELECT rowid AS rid FROM client_submissions
                WHERE session_id=s.value ORDER BY rowid DESC LIMIT -1
            ) ordered CROSS JOIN client_submissions c ON c.rowid=ordered.rid
            WHERE CASE
                WHEN c.execution_state='rejected' THEN 0
                WHEN json_valid(c.receipt) IS NOT 1 THEN 1
                WHEN json_type(c.receipt,'$.accepted')='false' THEN 0
                WHEN json_type(c.receipt,'$.accepted') IS NOT 'true' AND
                     (json_type(c.receipt,'$.accepted') IS NOT NULL OR
                      COALESCE(json_extract(c.receipt,'$.disposition'),'') NOT IN ('accepted','duplicate','steered')) THEN 1
                WHEN json_valid(c.payload) IS NOT 1 THEN 1
                WHEN json_extract(c.payload,'$.operation.kind')='compact'
                     THEN NOT octopus_is_compact_submission(c.payload)
                WHEN c.execution_owner IS NOT NULL AND c.execution_owner<>c.request_id THEN 0
                WHEN c.execution_state='withdrawn' AND c.delivery_state='none'
                     AND json_extract(c.receipt,'$.disposition')='steered' THEN 0
                WHEN c.execution_owner IS NULL AND json_extract(c.receipt,'$.disposition')='steered'
                     AND NOT (c.execution_state IN ('pending','unknown')
                              AND COALESCE(c.reason_code,'') IN (SELECT value FROM json_each(:requeued))) THEN 0
                ELSE 1 END
            LIMIT 1
        )
        """,
        {"sessions": json.dumps(ids), "requeued": json.dumps(sorted(_REQUEUED_STEER_REASONS))},
    )
    resolved: dict[str, tuple[Literal["select", "suspicious"], _BuildCandidate | None]] = {}
    for row in rows:
        candidate = _build_candidate(row)
        resolved[row[0]] = ("select" if candidate else "suspicious", candidate)
    return resolved


async def _latest_independent_build_request(
    tx: Transaction, session_id: str,
) -> tuple[Literal["select", "suspicious", "none"], _BuildCandidate | None]:
    found = (await _latest_independent_build_requests(tx, (session_id,))).get(session_id)
    if found is None:
        return "none", None
    return found


def _build_outcome(terminal: tuple[Any, ...]) -> dict[str, Any] | None:
    """An invalid saved result cannot certify this request or break unrelated Apps."""
    try:
        outcome = TurnOutcome.model_validate(saved_terminal_outcome(terminal[:-1], terminal[-1]))
    except (TypeError, ValueError, RecursionError):
        return None
    if outcome.request_id != terminal[6] or outcome.operation != "message":
        return None
    return outcome.model_dump(mode="json")


async def _batch_build_terminals(
    tx: Transaction, pairs: Iterable[tuple[str, str]],
) -> dict[tuple[str, str], dict[str, Any]]:
    items = list(dict.fromkeys(pairs))
    if not items:
        return {}
    rows = await tx.fetch_all(
        f"WITH targets(session_id, request_id) AS ("
        f"  SELECT json_extract(value, '$[0]'), json_extract(value, '$[1]') FROM json_each(?)"
        f") "
        f"SELECT t.session_id, t.request_id, {FACT_COLUMNS}, m.cost, s.backend "
        f"FROM targets t "
        f"JOIN messages m ON m.session_id = t.session_id AND m.terminal_request_id = t.request_id AND m.type = 'result' "
        f"JOIN sessions s ON s.id = m.session_id",
        (json.dumps(items),),
    )
    terminals: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        sid, rid = row[0], row[1]
        outcome = _build_outcome(row[2:])
        if outcome is not None:
            terminals[(sid, rid)] = outcome
    return terminals


def _derive_latest_build(
    app_row: dict[str, Any],
    candidate: _BuildCandidate | None,
    terminal_outcome: dict[str, Any] | None,
) -> dict[str, Any]:
    if candidate is None:
        return dict(_UNKNOWN_LATEST_BUILD)
    rid = candidate.request_id
    if terminal_outcome is not None and candidate.can_use_terminal:
        status = terminal_outcome.get("status")
        if status == "success":
            return {"state": "succeeded", "request_id": rid, "error": None}
        if status == "failed":
            message = terminal_outcome.get("message") or terminal_outcome.get("code") or "The build failed."
            return {"state": "failed", "request_id": rid, "error": str(message)}
        if status == "interrupted":
            message = terminal_outcome.get("message") or "The build was interrupted."
            return {"state": "interrupted", "request_id": rid, "error": str(message)}
    if candidate.execution_state == "withdrawn":
        pre_exec = (
            candidate.delivery_state == "none"
            and not candidate.native_inputs
            and (candidate.reason_code in _PRE_EXECUTION_WITHDRAWAL_REASONS)
        )
        return {
            "state": "interrupted",
            "request_id": rid,
            "error": "Withdrawn before execution started." if pre_exec else "The build was interrupted.",
        }
    if candidate.execution_state in {"pending", "running"} and app_row["status"] == "building":
        return {"state": "building", "request_id": rid, "error": None}
    return {
        "state": "unconfirmed",
        "request_id": rid,
        "error": _UNCONFIRMED_REASON_MESSAGES.get(
            candidate.reason_code or "", "The build ended without a confirmed result.",
        ),
    }


async def _attach_latest_builds(tx: Transaction, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Populate `latest_build` for every row from the caller's single SQLite snapshot."""
    if not rows:
        return rows
    session_ids = list(dict.fromkeys(row["session_id"] for row in rows if row.get("session_id")))
    bindings: dict[str, tuple[Any, Any]] = {}
    if session_ids:
        binding_rows = await tx.fetch_all(
            "SELECT id, user_id, app_id FROM sessions WHERE id IN (SELECT value FROM json_each(?))",
            (json.dumps(session_ids),),
        )
        bindings = {b[0]: (b[1], b[2]) for b in binding_rows}
    valid_session_ids: list[str] = []
    valid_for_app: set[str] = set()
    for row in rows:
        sid = row.get("session_id")
        binding = bindings.get(sid) if sid else None
        if binding is not None and binding[0] == row.get("user_id") and binding[1] in (None, row["id"]):
            valid_for_app.add(row["id"])
            if sid and sid not in valid_session_ids:
                valid_session_ids.append(sid)
    candidates = await _latest_independent_build_requests(tx, valid_session_ids) if valid_session_ids else {}
    terminal_pairs = [
        (sid, cand.request_id)
        for sid, (verdict, cand) in candidates.items()
        if verdict == "select" and cand is not None
    ]
    terminals = await _batch_build_terminals(tx, terminal_pairs) if terminal_pairs else {}
    for row in rows:
        sid = row.get("session_id")
        if row["id"] not in valid_for_app or not sid:
            row["latest_build"] = dict(_UNKNOWN_LATEST_BUILD)
            continue
        found = candidates.get(sid)
        if found is None or found[0] != "select" or found[1] is None:
            row["latest_build"] = dict(_UNKNOWN_LATEST_BUILD)
            continue
        candidate = found[1]
        row["latest_build"] = _derive_latest_build(row, candidate, terminals.get((sid, candidate.request_id)))
    return rows


@dataclass(frozen=True)
class BuildAdmission:
    """Facts used for this brief only. No admission rights survive the input commit."""

    app_id: str
    user_id: str
    agent_id: str
    directory: BuildDirectory
    working_dir: str
    name: str
    entrypoint: str
    initialize: bool

    def check_directory(self) -> None:
        self.directory.require_current(self.working_dir)

    async def verify(self, tx: Transaction, session_id: str) -> None:
        current = await tx.fetch_one(
            "SELECT 1 FROM applications a JOIN sessions s ON s.id=a.session_id "
            "JOIN agents g ON g.id=a.agent_id AND g.user_id=a.user_id "
            "WHERE a.id=? AND a.user_id=? AND a.agent_id=? AND a.app_dir=? AND s.working_dir=? "
            "AND a.name=? COLLATE BINARY AND a.entrypoint=? AND a.deletion IS NULL AND s.id=? "
            "AND s.user_id=a.user_id AND s.agent_id=a.agent_id AND (s.app_id IS NULL OR s.app_id=a.id) "
            "AND s.archived=0 AND g.archived=0 AND g.deletion_pending=0",
            (self.app_id, self.user_id, self.agent_id, self.directory.app_dir, self.working_dir,
             self.name, self.entrypoint, session_id),
        )
        if not current or not await owner_is_available(tx, self.user_id):
            raise BuildRefused("Application or builder changed before admission")
        if self.initialize:
            from .sessions import require_empty_builder

            await require_empty_builder(tx, session_id)


class ApplicationDeleting(ValueError):
    """Admission refused while the application's deletion remains unfinished."""


class ApplicationNameConflict(Exception):
    """The active application name is already held by another app in the account."""


type ApplicationVisibilityField = Literal["archived", "pinned"]
type ApplicationVisibilityRefusal = Literal["missing", "deleting", "owner_unavailable", "archived"]


async def _execute_application_write(tx: Transaction, sql: str, parameters: Iterable[Any]) -> None:
    try:
        await tx.execute(sql, parameters)
    except sqlite3.IntegrityError as error:
        # SQLite reports this unique expression index by name.
        if (
            getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_CONSTRAINT_UNIQUE
            and str(error) == "UNIQUE constraint failed: index 'applications_name_unique'"
        ):
            raise ApplicationNameConflict() from error
        raise


_WRITER_CHAIN = """
    WITH RECURSIVE chain(id,user_id,origin,parent,app_id) AS (
        SELECT id,user_id,origin,parent_session_id,app_id FROM sessions WHERE id=?
        UNION
        SELECT s.id,s.user_id,s.origin,s.parent_session_id,s.app_id
        FROM chain c JOIN sessions s ON s.id=c.parent AND s.user_id IS c.user_id
        WHERE c.origin='delegation'
    )
"""

_WRITER_APPLICATION = _WRITER_CHAIN + """
    SELECT DISTINCT a.id,a.app_dir,a.deletion FROM chain c JOIN applications a
      ON a.user_id IS c.user_id AND (a.id=c.app_id OR a.session_id=c.id)
"""


async def application_deletion_blocks_session(tx: Transaction, session_id: str) -> bool:
    blocked = await tx.fetch_one(_WRITER_APPLICATION + " WHERE a.deletion IS NOT NULL LIMIT 1", (session_id,))
    return blocked is not None


async def writer_blocked(tx: Transaction, session_id: str) -> bool:
    if not tx.blocked_app_writers:
        return False
    owner = await writer_application(tx, session_id)
    return owner is not None and owner[0] in tx.blocked_app_writers


async def require_application_writable(tx: Transaction, session_id: str) -> None:
    if await writer_blocked(tx, session_id):
        raise ApplicationDeleting(EXIT_MESSAGE)
    if await application_deletion_blocks_session(tx, session_id):
        raise ApplicationDeleting("Application deletion is unfinished; retry deletion before writing")


async def writer_application(tx: Transaction, session_id: str) -> tuple[str, str] | None:
    """Follow delegated work to the account's builder or App conversation."""
    row = await tx.fetch_one(_WRITER_APPLICATION, (session_id,))
    return (row[0], row[1]) if row else None


async def retain_application_session_owner(tx: Transaction, session_id: str) -> str | None:
    """Retain the same-account owner before unbinding or creating a shared Rewind."""
    rows = await tx.fetch_all(
        _WRITER_CHAIN + """
        SELECT c.app_id, a.id FROM chain c LEFT JOIN applications a
          ON a.session_id=c.id AND a.user_id IS c.user_id
        """, (session_id,),
    )
    owners = {value for row in rows for value in row if value is not None}
    if len(owners) > 1:
        raise ValueError("Application builder has multiple owners")
    if not owners:
        return None
    app_id = owners.pop()
    await tx.execute("UPDATE sessions SET app_id=? WHERE id=? AND app_id IS NULL", (app_id, session_id))
    return app_id


# Recovery, online deletion and offline export must inspect the same original writers.
WRITER_SESSION_IDS = """WITH RECURSIVE writers(id,user_id) AS (
    SELECT s.id,s.user_id FROM applications a JOIN sessions s
      ON a.user_id IS s.user_id AND (s.app_id=a.id OR s.id=a.session_id)
    WHERE a.id=? AND ? IS NULL
    UNION
    SELECT id,user_id FROM sessions WHERE id=?
    UNION
    SELECT s.id,s.user_id FROM writers w JOIN sessions s
      ON s.parent_session_id=w.id AND s.user_id IS w.user_id WHERE s.origin='delegation'
) SELECT id FROM writers"""
WRITER_EXECUTIONS = """
    SELECT session_id,request_id,execution_generation,execution_boot,process_group
    FROM client_submissions WHERE session_id IN (SELECT value FROM json_each(?))
    AND (process_group IS NOT NULL OR execution_state='running' OR
         (execution_state='unknown' AND execution_generation IS NOT NULL))
    AND NOT (process_group IS NULL AND delivery_state='none' AND json_array_length(native_inputs)>0
             AND NOT EXISTS (SELECT 1 FROM json_each(native_inputs)
                             WHERE json_extract(value,'$.state') NOT IN ('not_sent','rejected')))"""


async def _writer_session_ids(tx: Transaction, app_id: str, subtree: str | None = None) -> list[str]:
    rows = await tx.fetch_all(WRITER_SESSION_IDS, (app_id, subtree, subtree))
    return [row[0] for row in rows]


class ApplicationsMixin(DatabaseBase):

    async def blocked_writer(self, session_id: str) -> bool:
        if not self.blocked_app_writers:
            return False
        return await self.writer_app_id(session_id) in self.blocked_app_writers

    async def writer_app_id(self, session_id: str) -> str | None:
        async with self.transaction(write=False) as tx:
            owner = await writer_application(tx, session_id)
        return owner[0] if owner else None

    async def application_writer_facts(
        self, app_id: str, *, subtree: str | None = None,
    ) -> tuple[list[str], list[tuple[str, str, str | None, str | None, int | None]], list[str]]:
        """Original identities before input classification, unbinding or cascade."""
        async with self.transaction(write=False) as tx:
            ids = await _writer_session_ids(tx, app_id, subtree)
            params = (json.dumps(ids),)
            executions = await tx.fetch_all(WRITER_EXECUTIONS, params)
            tasks = await tx.fetch_all(
                "SELECT id FROM bg_tasks WHERE session_id IN (SELECT value FROM json_each(?)) "
                "AND status IN ('running','pending')", params,
            )
        return ids, [tuple(row) for row in executions], [r[0] for r in tasks]

    async def authorize_session_git(self, session_id: str) -> str | None:
        """Capture ownership before Git starts, even if a delegate is later deleted."""
        async with self.transaction(write=False) as tx:
            rows = await tx.fetch_all(_WRITER_APPLICATION, (session_id,))
            if not rows and await tx.fetch_one("SELECT 1 FROM sessions WHERE id=?", (session_id,)):
                return None
        if len(rows) != 1:
            raise ValueError("The original Git session has no current ownership binding")
        app_id, _, deletion = rows[0]
        if app_id in self.blocked_app_writers:
            raise ApplicationDeleting(EXIT_MESSAGE)
        if deletion is not None:
            raise ApplicationDeleting("Application deletion is unfinished; retry deletion before writing")
        return app_id

    async def require_application_session_writable(self, session_id: str) -> None:
        async with self.transaction(write=False) as tx:
            await require_application_writable(tx, session_id)

    async def set_application_deletion(self, app_id: str, state: dict[str, Any]) -> None:
        async with self.transaction(write=True) as tx:
            await tx.execute("UPDATE applications SET deletion=? WHERE id=?", (json.dumps(state), app_id))

    async def application_session_ids(self, app_id: str) -> list[str]:
        """Exact current and retained build/conversation relationships, no cwd inference."""
        async with self.transaction(write=False) as tx:
            return await _writer_session_ids(tx, app_id)

    async def application_conversation_ids(self, app_id: str) -> list[str]:
        """Include archived conversations, excluding builders and foreign bindings."""
        async with self.transaction(write=False) as tx:
            rows = await tx.fetch_all(
                "SELECT s.id FROM sessions s JOIN applications a ON s.app_id=a.id AND s.user_id IS a.user_id "
                "WHERE a.id=? AND s.origin='app' ORDER BY s.rowid",
                (app_id,),
            )
            return [row[0] for row in rows]

    async def retain_application_session_owner(self, session_id: str) -> str | None:
        """Keep a legacy builder's known relationship before replacing it."""
        async with self.transaction(write=True) as tx:
            return await retain_application_session_owner(tx, session_id)


    async def save_application(
        self,
        *,
        app_id: str,
        name: str,
        app_dir: str,
        created_at: str,
        user_id: str | None = None,
        updated_at: str,
        description: str = "",
        icon: str | None = None,
        agent_id: str | None = None,
        session_id: str | None = None,
        entrypoint: str = "index.html",
        status: str = "building",
    ) -> None:
        async with self.transaction(write=True) as tx:
            await _execute_application_write(
                tx,
                "INSERT INTO applications "
                "(id, name, description, icon, agent_id, session_id, app_dir, "
                " entrypoint, status, created_at, updated_at, user_id, "
                " pinned, pin_order) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, "
                f" {self._NEXT_PIN_ORDER.format(table='applications')})",
                (
                    app_id,
                    name,
                    description,
                    icon,
                    agent_id,
                    session_id,
                    app_dir,
                    entrypoint,
                    status,
                    created_at,
                    updated_at,
                    user_id,
                ),
            )

    async def load_applications(
        self,
        *,
        include_archived: bool = False,
        only_archived: bool = False,
        user_id: str | None = None,
        include_latest_build: bool = False,
    ) -> list[dict[str, Any]]:
        async with self.transaction(write=False) as tx:
            clauses: list[str] = []
            params: list[Any] = []
            if only_archived:
                clauses.append("archived = 1")
            elif not include_archived:
                clauses.append("archived = 0")
            if user_id is not None:
                clauses.append("user_id = ?")
                params.append(user_id)
            where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
            cursor = await tx.execute(
                f"SELECT {self._APPLICATION_COLS} FROM applications{where} "
                "ORDER BY created_at ASC",
                params,
            )
            rows = [self._row_to_application(r) for r in await cursor.fetchall()]
            if include_latest_build:
                await _attach_latest_builds(tx, rows)
            return rows

    async def get_application(
        self, app_id: str, user_id: str | None = None, *,
        lock_admission: DatabaseLockAdmission | None = None,
        include_latest_build: bool = False,
    ) -> dict[str, Any] | None:
        """One application, scoped when a scope is given — `None` for "belongs
        to someone else" as well as "does not exist"."""
        async with self.transaction(write=False, lock_admission=lock_admission) as tx:
            sql = f"SELECT {self._APPLICATION_COLS} FROM applications WHERE id = ?"
            params: list[Any] = [app_id]
            if user_id is not None:
                sql += " AND user_id = ?"
                params.append(user_id)
            cursor = await tx.execute(sql, params)
            raw = await cursor.fetchone()
            if not raw:
                return None
            row = self._row_to_application(raw)
            if include_latest_build:
                await _attach_latest_builds(tx, [row])
            return row

    async def get_applications_for_session(
        self, session_id: str, *, lock_admission: DatabaseLockAdmission | None = None,
        include_latest_build: bool = False,
    ) -> list[dict[str, Any]]:
        """Return all applications bound to this build session."""
        async with self.transaction(write=False, lock_admission=lock_admission) as tx:
            raw_rows = await tx.fetch_all(
                f"SELECT {self._APPLICATION_COLS} FROM applications WHERE session_id=?", (session_id,),
            )
            rows = [self._row_to_application(row) for row in raw_rows]
            if include_latest_build:
                await _attach_latest_builds(tx, rows)
            return rows

    async def get_application_build_projection(
        self, app_id: str, session_id: str, *, unconfirmed_request_id: str | None,
        recover_original_terminal: bool, lock_admission: DatabaseLockAdmission,
    ) -> tuple[dict[str, Any], tuple[str, dict[str, Any]] | None] | None:
        """Read the current build and the committed result that can settle it."""
        async with self.transaction(write=False, lock_admission=lock_admission) as tx:
            row = await tx.fetch_one(
                f"SELECT {self._APPLICATION_COLS} FROM applications "
                "WHERE id=? AND session_id=? AND deletion IS NULL AND status='building'", (app_id, session_id),
            )
            if row is None:
                return None
            terminal = None
            if unconfirmed_request_id is not None:
                withdrawn_steer = await tx.fetch_one(
                    "SELECT 1 FROM client_submissions WHERE session_id=? AND request_id=? "
                    "AND execution_state='withdrawn' AND delivery_state='none' "
                    "AND json_extract(receipt,'$.disposition')='steered'", (session_id, unconfirmed_request_id),
                )
                if withdrawn_steer is not None:
                    # Only a stored terminal can settle the previously blocked
                    # root. The withdrawn steer supplies no build outcome.
                    verdict, latest = await _latest_independent_build_request(tx, session_id)
                    if verdict != "select" or latest is None:
                        return None
                    terminal = await tx.fetch_one(
                        _BUILD_TERMINAL + "?", (session_id, latest.request_id),
                    )
                    if terminal is None or terminal[3] is None:
                        return None
            if terminal is None and recover_original_terminal and unconfirmed_request_id is not None:
                terminal = await tx.fetch_one(
                    _BUILD_TERMINAL + "?", (session_id, unconfirmed_request_id),
                )
            outcome = _build_outcome(terminal) if terminal is not None else None
            result = (terminal[6], outcome) if terminal is not None and outcome is not None else None
            return self._row_to_application(row), result

    async def update_application(self, app_id: str, **fields: Any) -> None:
        """Patch any of: name, description, icon, icon_src, agent_id,
        session_id, entrypoint, status, error, updated_at, last_built_at.

        Anything not on the list is ignored rather than written — which is why
        `icon_src` has to be added here explicitly even though only `_evaluate`
        ever sets it. (The API models keep it out of Create/Update, so this
        list is not the thing protecting it from clients.)
        """
        async with self.transaction(write=True) as tx:
            allowed = {
                "name", "description", "icon", "icon_src", "agent_id",
                "session_id", "entrypoint", "status", "error",
                "updated_at", "last_built_at",
            }
            updates = {k: v for k, v in fields.items() if k in allowed}
            if not updates:
                return
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            await _execute_application_write(
                tx,
                f"UPDATE applications SET {set_clause} WHERE id = ?",
                list(updates.values()) + [app_id],
            )

    async def project_application_terminal(
        self, expected: dict[str, Any], fields: dict[str, Any],
        *, completion: RequestCompletion | None = None,
        preparation_failure: bool = False, unavailable_request_id: str | None = None,
        lock_admission: DatabaseLockAdmission | None = None,
    ) -> tuple[dict[str, Any], bool] | None:
        """Commit an evaluation or preparation diagnostic while it still owns the projection.

        Input admission uses this same writer transaction to set building, so
        a new input cannot slip between the final check and this projection.
        Filesystem I/O and backend retirement belong outside this transaction.
        Return the row and whether this transaction confirmed a build result.
        """
        async with self.transaction(write=True, lock_admission=lock_admission) as tx:
            raw = await tx.fetch_one(
                f"SELECT {self._APPLICATION_COLS} FROM applications WHERE id=?", (expected["id"],),
            )
            if raw is None:
                return None
            row = self._row_to_application(raw)
            if (row["deletion"] is not None or any(row[key] != expected[key] for key in (
                    "user_id", "session_id", "app_dir", "entrypoint"))
                    or not await owner_is_available(tx, row["user_id"])):
                return None
            if row["status"] == "building" and completion is None and not preparation_failure:
                # A metadata edit may save the path while the original build
                # or its preparation still owns the terminal projection.
                return None
            sid = row["session_id"]
            binding = await tx.fetch_one("SELECT user_id,app_id FROM sessions WHERE id=?", (sid,))
            if binding is not None and (binding[0] != row["user_id"] or binding[1] not in {None, row["id"]}):
                return None
            verdict, latest = await _latest_independent_build_request(tx, sid)
            latest_id = latest.request_id if verdict == "select" and latest is not None else None
            if preparation_failure and unavailable_request_id is None and verdict != "none":
                return None  # Admission transfers projection ownership, even before its observer runs.
            diagnostic_request = unavailable_request_id
            unavailable_execution = unavailable_request_id
            ended_inputs: tuple[str, ...] = ()
            confirmed = False
            if completion is not None:
                if (completion.input_request_id != completion.request_id or row["status"] != "building"
                        or latest_id != completion.request_id):
                    return None
                if completion.ended_owner_inputs:
                    if completion.input_request_id not in completion.ended_owner_inputs:
                        return None
                    # This exact set stopped with the original Owner. Carrier
                    # links cannot add inputs to it.
                    ended_inputs = completion.ended_owner_inputs
                if completion.recording_state == "committed" and completion.outcome is not None:
                    terminal = await tx.fetch_one(
                        _BUILD_TERMINAL + "?", (sid, completion.request_id),
                    )
                    if terminal is None or _build_outcome(terminal) != completion.outcome.model_dump(mode="json"):
                        return None
                    confirmed = latest is not None and latest.can_use_terminal
                else:
                    if not ended_inputs:
                        diagnostic_request = completion.input_request_id
                        if completion.state == "unavailable":
                            unavailable_execution = completion.request_id
            if unavailable_request_id is not None and latest_id != unavailable_request_id:
                return None
            if await _has_active_build_input(tx, sid, ended_inputs, diagnostic_request, unavailable_execution):
                return None
            if preparation_failure and (row["status"] not in {"building", "failed"} or any(
                    row[key] != expected[key] for key in ("status", "error", "updated_at"))):
                return None
            updates = {key: value for key, value in fields.items() if key in {
                "status", "error", "last_built_at", "icon_src", "updated_at",
            }}
            if not confirmed:
                updates.pop("last_built_at", None)
            if preparation_failure and "session_id" in fields:
                updates["session_id"] = fields["session_id"]
            await tx.execute(
                "UPDATE applications SET " + ", ".join(f"{key}=?" for key in updates) + " WHERE id=?",
                (*updates.values(), row["id"]),
            )
            result_row = {**row, **updates}
            await _attach_latest_builds(tx, [result_row])
            return result_row, confirmed

    async def recover_application_build(
        self, expected: dict[str, Any], *, built: bool, icon_src: str | None, now: str,
    ) -> None:
        """Settle an abandoned build only after startup has retired all writers."""
        async with self.transaction(write=True) as tx:
            raw = await tx.fetch_one(
                f"SELECT {self._APPLICATION_COLS} FROM applications WHERE id=?", (expected["id"],),
            )
            if raw is None:
                return
            row = self._row_to_application(raw)
            if row["status"] != "building" or row["deletion"] is not None:
                return
            if any(row[k] != expected[k] for k in ("user_id", "session_id", "app_dir", "entrypoint")):
                raise RuntimeError("Application binding changed during startup")
            sid = row["session_id"]
            if sid and await _has_active_build_input(tx, sid):
                raise RuntimeError("Build input still active during startup")
            verdict, candidate = await _latest_independent_build_request(tx, sid) if sid else ("none", None)
            status = "ready" if built else "failed"
            error = None if built else f"{row['entrypoint']} is unavailable."
            if verdict == "none":
                status, error = "failed", "failed to prepare the build session: interrupted during preparation"
            await _attach_latest_builds(tx, [row])
            # A withdrawn input can display interrupted without a terminal.
            confirmed = (candidate is not None and candidate.can_use_terminal
                         and row["latest_build"]["request_id"] == candidate.request_id
                         and row["latest_build"]["state"] in ("succeeded", "failed", "interrupted")
                         and candidate.execution_state != "withdrawn")
            await tx.execute(
                "UPDATE applications SET status=?,error=?,icon_src=?,updated_at=?,"
                "last_built_at=CASE WHEN ? THEN ? ELSE last_built_at END WHERE id=?",
                (status, error, icon_src, now, confirmed, now, row["id"]),
            )

    async def recheck_application_entry(
        self, expected: dict[str, Any], fields: dict[str, Any], *,
        before_commit: Callable[[], None],
        lock_admission: DatabaseLockAdmission | None = None,
    ) -> dict[str, Any] | None:
        """Independently recheck entrypoint/icon after a non-build write lease exits.

        Never modifies `last_built_at` or `latest_build`, and returns None when
        the row moved/deleted/entered building or when nothing effective changed.
        """
        async with self.transaction(write=True, lock_admission=lock_admission, before_commit=before_commit) as tx:
            raw = await tx.fetch_one(
                f"SELECT {self._APPLICATION_COLS} FROM applications WHERE id=?",
                (expected["id"],),
            )
            if raw is None:
                return None
            row = self._row_to_application(raw)
            if (row["deletion"] is not None or row["status"] == "building"
                    or any(row[key] != expected[key] for key in (
                        "user_id", "session_id", "app_dir", "entrypoint", "status", "error",
                    ))
                    or not await owner_is_available(tx, row["user_id"])):
                return None
            updates = {
                key: value for key, value in fields.items()
                if key in {"status", "error", "icon_src", "updated_at"}
            }
            if not any(
                key in updates and updates[key] != row[key]
                for key in ("status", "error", "icon_src")
            ):
                return None
            await tx.execute(
                "UPDATE applications SET " + ", ".join(f"{key}=?" for key in updates) + " WHERE id=?",
                (*updates.values(), row["id"]),
            )
            result_row = {**row, **updates}
            await _attach_latest_builds(tx, [result_row])
            return result_row

    async def set_application_visibility(
        self, app_id: str, user_id: str | None, *, field: ApplicationVisibilityField,
        value: bool, updated_at: str,
    ) -> tuple[dict[str, Any], bool] | ApplicationVisibilityRefusal:
        """Check write eligibility and capture the row in the metadata transaction."""
        async with self.transaction(write=True) as tx:
            select = f"SELECT {self._APPLICATION_COLS} FROM applications WHERE id=? AND user_id IS ?"
            scope = (app_id, user_id)
            raw = await tx.fetch_one(select, scope)
            if raw is None:
                return "missing"
            row = self._row_to_application(raw)
            if row["deletion"] is not None:
                return "deleting"
            if not await owner_is_available(tx, user_id):
                return "owner_unavailable"

            if field == "archived":
                if row["archived"] == value:
                    await _attach_latest_builds(tx, [row])
                    return row, False
                await _execute_application_write(
                    tx, "UPDATE applications SET archived = ?, updated_at = ? WHERE id = ?",
                    (int(value), updated_at, app_id),
                )
                if not value:
                    await self._set_pinned(tx, "applications", app_id, True)
            else:
                if row["archived"]:
                    return "archived"
                if row["pinned"] == value:
                    await _attach_latest_builds(tx, [row])
                    return row, False
                await self._set_pinned(tx, "applications", app_id, value)

            updated = await tx.fetch_one(select, scope)
            assert updated is not None
            result_row = self._row_to_application(updated)
            await _attach_latest_builds(tx, [result_row])
            return result_row, True

    async def reorder_application_pins(
        self, ordered_ids: list[str], *, user_id: str | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Validate, reorder and capture changed rows in the same commit."""
        async with self.transaction(write=True) as tx:
            before = await self._ordered_pins(tx, "applications", user_id=user_id)
            stray = [identifier for identifier in ordered_ids if identifier not in before]
            if stray:
                raise ValueError(f"Not a pinned application: {', '.join(stray)}")
            await self._reorder_pins(tx, "applications", ordered_ids, before, user_id=user_id)

            scope = "archived=0" + (" AND user_id=?" if user_id is not None else "")
            params = (user_id,) if user_id is not None else ()
            rows = await tx.fetch_all(
                f"SELECT {self._APPLICATION_COLS} FROM applications WHERE {scope} ORDER BY created_at ASC",
                params,
            )
            after = [self._row_to_application(row) for row in rows]
            await _attach_latest_builds(tx, after)
            changed = [row for row in after if row["id"] in before and row["pin_order"] != before[row["id"]]]
            return after, changed

    async def delete_application(
        self, app_id: str, *, release_rewind_worktree: bool = False,
    ) -> tuple[bool, dict[str, str]]:
        async with self.transaction(write=True) as tx:
            updates: dict[str, str] = {}
            if release_rewind_worktree:
                rows = await tx.fetch_all(
                    "UPDATE sessions SET fork_metadata=json_remove(fork_metadata, '$.rewind_worktree_id') "
                    "WHERE fork_status='ready' "
                    "AND CASE WHEN json_valid(fork_metadata) THEN json_type(fork_metadata, '$.rewind_worktree_id') END IS NOT NULL "
                    "AND EXISTS (SELECT 1 FROM applications a WHERE a.id=? AND a.user_id IS sessions.user_id "
                    "AND (a.id=sessions.app_id OR a.session_id=sessions.id)) "
                    "RETURNING id, fork_metadata",
                    (app_id,),
                )
                updates = dict(rows)
            cursor = await tx.execute(
                "DELETE FROM applications WHERE id = ?", (app_id,)
            )
            return cursor.rowcount > 0, updates
