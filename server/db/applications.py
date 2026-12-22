"""Applications — the agent-built web apps.

One slice of the persistence layer. These were methods on a single 2,600-line
`Database` class; splitting them by domain (§3 A4) keeps each file about one
subject, while `Database` still presents them as one object so no call site
changed.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, Literal

from ..runtime_record_reads import FACT_COLUMNS, saved_terminal_outcome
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
# The disposition changes when a steer becomes a separate input, either by
# independent claim or by requeue after native rejection. Active inputs are
# checked independently of this order.
_INDEPENDENT_BUILD_INPUT = (
    "(i.execution_owner IS NULL OR i.execution_owner=i.request_id) "
    "AND json_extract(i.receipt,'$.disposition') IS NOT 'steered'"
)
_LATEST_INDEPENDENT_BUILD = (
    "SELECT i.request_id FROM client_submissions i WHERE i.session_id=? AND " + _MESSAGE_INPUT
    + " AND " + _INDEPENDENT_BUILD_INPUT + " ORDER BY i.rowid DESC LIMIT 1"
)
_BUILD_TERMINAL = (f"SELECT {FACT_COLUMNS},m.cost,s.backend FROM messages m JOIN sessions s ON s.id=m.session_id "
                   "WHERE m.session_id=? AND m.type='result' AND m.terminal_request_id=")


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


async def application_deletion_blocks_session(tx: Transaction, session_id: str) -> bool:
    blocked = await tx.fetch_one(
        "SELECT 1 FROM applications a JOIN sessions s ON "
        "(a.id=s.app_id OR a.session_id=s.id) AND a.user_id IS s.user_id "
        "WHERE s.id=? AND a.deletion IS NOT NULL LIMIT 1", (session_id,),
    )
    return blocked is not None


async def require_application_writable(tx: Transaction, session_id: str) -> None:
    if await application_deletion_blocks_session(tx, session_id):
        raise ApplicationDeleting("Application deletion is unfinished; retry deletion before writing")


async def retain_application_session_owner(tx: Transaction, session_id: str) -> str | None:
    """Resolve and retain the known relationship within the caller's commit."""
    rows = await tx.fetch_all(
        "SELECT s.app_id, a.id FROM sessions s LEFT JOIN applications a ON "
        "a.session_id=s.id AND a.user_id IS s.user_id WHERE s.id=?", (session_id,),
    )
    owners = {value for row in rows for value in row if value is not None}
    if len(owners) > 1:
        raise ValueError("Application builder has multiple owners")
    if not owners:
        return None
    app_id = owners.pop()
    await tx.execute("UPDATE sessions SET app_id=? WHERE id=? AND app_id IS NULL", (app_id, session_id))
    return app_id


class ApplicationsMixin(DatabaseBase):

    async def authorize_session_git(self, session_id: str) -> str | None:
        """Capture the exact application before any Git process can start."""
        async with self.transaction(write=False) as tx:
            rows = await tx.fetch_all(
                "SELECT a.id, a.deletion FROM sessions s LEFT JOIN applications a ON "
                "(a.id=s.app_id OR a.session_id=s.id) AND a.user_id IS s.user_id WHERE s.id=?",
                (session_id,),
            )
        if len(rows) != 1:
            raise ValueError("The original Git session has no current ownership binding")
        app_id, deletion = rows[0]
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
            rows = await tx.fetch_all(
                "SELECT s.id FROM sessions s JOIN applications a ON "
                "(s.app_id=a.id OR s.id=a.session_id) AND s.user_id IS a.user_id WHERE a.id=?",
                (app_id,),
            )
            return [row[0] for row in rows]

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
            rows = await cursor.fetchall()
            return [self._row_to_application(r) for r in rows]

    async def get_application(
        self, app_id: str, user_id: str | None = None, *,
        lock_admission: DatabaseLockAdmission | None = None,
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
            row = await cursor.fetchone()
            return self._row_to_application(row) if row else None

    async def get_applications_for_session(
        self, session_id: str, *, lock_admission: DatabaseLockAdmission | None = None,
    ) -> list[dict[str, Any]]:
        """Return all applications bound to this build session."""
        async with self.transaction(write=False, lock_admission=lock_admission) as tx:
            rows = await tx.fetch_all(
                f"SELECT {self._APPLICATION_COLS} FROM applications WHERE session_id=?", (session_id,),
            )
            return [self._row_to_application(row) for row in rows]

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
                    terminal = await tx.fetch_one(
                        _BUILD_TERMINAL + f"({_LATEST_INDEPENDENT_BUILD})", (session_id, session_id),
                    )
                    if terminal is None or terminal[3] is None:
                        return None
            if terminal is None and recover_original_terminal and unconfirmed_request_id is not None:
                terminal = await tx.fetch_one(
                    _BUILD_TERMINAL + "?", (session_id, unconfirmed_request_id),
                )
            outcome = saved_terminal_outcome(terminal[:-1], terminal[-1]) if terminal is not None else None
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
    ) -> dict[str, Any] | None:
        """Commit an evaluation or preparation diagnostic while it still owns the projection.

        Input admission uses this same writer transaction to set building, so
        a new input cannot slip between the final check and this projection.
        Filesystem I/O and backend retirement belong outside this transaction.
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
            latest = await tx.fetch_one(_LATEST_INDEPENDENT_BUILD, (sid,))
            if preparation_failure and unavailable_request_id is None and latest is not None:
                return None  # Admission transfers projection ownership, even before its observer runs.
            diagnostic_request = unavailable_request_id
            unavailable_execution = unavailable_request_id
            ended_inputs: tuple[str, ...] = ()
            if completion is not None:
                if (completion.input_request_id != completion.request_id or row["status"] != "building"
                        or latest is None or latest[0] != completion.request_id):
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
                    if (terminal is None or saved_terminal_outcome(terminal[:-1], terminal[-1])
                            != completion.outcome.model_dump(mode="json")):
                        return None
                else:
                    if not ended_inputs:
                        diagnostic_request = completion.input_request_id
                        if completion.state == "unavailable":
                            unavailable_execution = completion.request_id
            if unavailable_request_id is not None and (latest is None or latest[0] != unavailable_request_id):
                return None
            active = await tx.fetch_one(
                "SELECT 1 FROM client_submissions i LEFT JOIN messages m ON " + _INPUT_TERMINAL +
                " WHERE i.session_id=? AND " + _MESSAGE_INPUT +
                " AND i.execution_state IN ('pending','running') AND m.terminal_request_id IS NULL "
                "AND i.request_id NOT IN (SELECT value FROM json_each(?)) "
                "AND i.request_id IS NOT ? "
                "AND NOT (? IS NOT NULL AND i.execution_owner IS ? AND i.delivery_state<>'none') LIMIT 1",
                (sid, json.dumps(ended_inputs), diagnostic_request, unavailable_execution, unavailable_execution),
            )
            if active:
                return None
            if preparation_failure and (row["status"] not in {"building", "failed"} or any(
                    row[key] != expected[key] for key in ("status", "error", "updated_at"))):
                return None
            updates = {key: value for key, value in fields.items() if key in {
                "status", "error", "last_built_at", "icon_src", "updated_at",
            }}
            if preparation_failure and "session_id" in fields:
                updates["session_id"] = fields["session_id"]
            await tx.execute(
                "UPDATE applications SET " + ", ".join(f"{key}=?" for key in updates) + " WHERE id=?",
                (*updates.values(), row["id"]),
            )
            return {**row, **updates}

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
                await self._set_pinned(tx, "applications", app_id, value)

            updated = await tx.fetch_one(select, scope)
            assert updated is not None
            return self._row_to_application(updated), True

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
