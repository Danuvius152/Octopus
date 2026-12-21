"""Background shell tasks that outlive the turn that started them.

One slice of the persistence layer. These were methods on a single 2,600-line
`Database` class; splitting them by domain (§3 A4) keeps each file about one
subject, while `Database` still presents them as one object so no call site
changed.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from .applications import require_application_writable
from .base import DatabaseBase
from .projection import RecordProjection
from .transaction import OptionalReadBudgetExceeded, Transaction

_SUMMARY = RecordProjection(
    "id", "session_id", "status", "exit_code", "truncated", "started_at", "completed_at",
    "idle_timeout_seconds", "timeout_seconds", "delivery_disposition",
    ("command", "command_preview"), ("description", "description_preview"),
    ("stop_reason", "stop_reason_preview"), ("delivery_error", "delivery_error_preview"),
    "output_preview", "has_output", "preview_truncated",
)


async def read_resume_bg_starts(
    tx: Transaction, session_id: str, requests: set[str],
) -> dict[str, set[str]]:
    """Read domain starts captured under the original requesting turn."""
    # The execution origin can identify a possible effect when a saved
    # return binding is malformed. Only a scoped tool receipt can settle it.
    rows = await tx.fetch_all("""
        WITH bindings AS MATERIALIZED (
            SELECT b.id,
                CASE WHEN json_valid(b.knowledge_context) THEN
                    CASE WHEN json_type(b.knowledge_context,'$.version')='integer'
                              AND json_extract(b.knowledge_context,'$.version')=1 THEN
                        CASE
                            WHEN json_type(b.knowledge_context,'$.value.return_binding.reference.session_id')='text'
                                 AND json_extract(b.knowledge_context,'$.value.return_binding.reference.session_id')=s.id
                                 AND json_type(b.knowledge_context,'$.value.return_binding.reference.request_id')='text'
                                 AND json_extract(b.knowledge_context,'$.value.return_binding.reference.request_id')<>''
                                 AND json_type(b.knowledge_context,'$.value.return_binding.reference.user_id') IN ('null','text')
                                 AND json_extract(b.knowledge_context,'$.value.return_binding.reference.user_id') IS s.user_id
                                THEN json_extract(b.knowledge_context,'$.value.return_binding.reference')
                            WHEN json_type(b.knowledge_context,'$.value.execution.origin')='object'
                                THEN json_extract(b.knowledge_context,'$.value.execution.origin')
                        END END END AS caller,
                s.user_id
            FROM bg_tasks b JOIN sessions s ON s.id=b.session_id WHERE b.session_id=?
        )
        SELECT json_extract(caller,'$.request_id'), id FROM bindings
        WHERE json_extract(caller,'$.session_id')=? AND json_extract(caller,'$.user_id') IS user_id
          AND json_extract(caller,'$.request_id') IN (SELECT value FROM json_each(?))
        LIMIT 4097
    """, (session_id, session_id, json.dumps(sorted(requests))))
    if len(rows) > 4096:
        raise OptionalReadBudgetExceeded()
    effects: dict[str, set[str]] = {}
    for request_id, task_id in rows:
        effects.setdefault(request_id, set()).add(task_id)
    return effects


class BgTasksMixin(DatabaseBase):
    # --- Background tasks (cross-turn) ---


    async def create_bg_task(
        self,
        task_id: str,
        session_id: str,
        command: str,
        description: str | None,
        working_dir: str,
        started_at: str,
        idle_timeout_seconds: int | None = None,
        timeout_seconds: int | None = None,
        work_id: str | None = None,
        knowledge_context: str | None = None,
        *,
        before_commit: Callable[[], None] | None = None,
    ) -> None:
        async with self.transaction(write=True, before_commit=before_commit) as tx:
            await require_application_writable(tx, session_id)
            await tx.execute(
                "INSERT INTO bg_tasks "
                "(id, session_id, command, description, working_dir, status, "
                " stdout, stderr, truncated, started_at, idle_timeout_seconds, timeout_seconds, work_id, knowledge_context) "
                "VALUES (?, ?, ?, ?, ?, 'running', '', '', 0, ?, ?, ?, ?, ?)",
                (task_id, session_id, command, description, working_dir, started_at,
                 idle_timeout_seconds, timeout_seconds, work_id, knowledge_context),
            )

    async def update_bg_task(self, task_id: str, **fields: Any) -> None:
        """Patch task progress or its server-encoded return context."""
        async with self.transaction(write=True) as tx:
            allowed = {
                "status",
                "exit_code",
                "stdout",
                "stderr",
                "truncated",
                "completed_at",
                "stop_reason",
                "knowledge_context",
                "delivery_disposition",
                "delivery_error",
            }
            updates: dict[str, Any] = {}
            for k, v in fields.items():
                if k not in allowed:
                    continue
                if k == "truncated":
                    updates[k] = int(bool(v))
                else:
                    updates[k] = v
            if not updates:
                return
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            values = list(updates.values()) + [task_id]
            await tx.execute(
                f"UPDATE bg_tasks SET {set_clause} WHERE id = ?", values
            )

    async def get_bg_task(self, task_id: str) -> dict[str, Any] | None:
        async with self.transaction(write=False) as tx:
            cursor = await tx.execute(
                f"SELECT {self._BG_TASK_COLS} FROM bg_tasks WHERE id = ?", (task_id,)
            )
            row = await cursor.fetchone()
            return self._row_to_bg_task(row) if row else None

    async def list_bg_task_summaries(self, session_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
        async with self.transaction(write=False) as tx:
            rows = await tx.fetch_all(
                f"SELECT {_SUMMARY} FROM bg_tasks WHERE session_id = ? ORDER BY started_at DESC LIMIT ?",
                (session_id, limit),
            )
            return [_SUMMARY.read(row) for row in rows]

    async def get_bg_task_summary(self, session_id: str, task_id: str) -> dict[str, Any] | None:
        async with self.transaction(write=False) as tx:
            row = await tx.fetch_one(
                f"SELECT {_SUMMARY} FROM bg_tasks WHERE id = ? AND session_id = ?",
                (task_id, session_id),
            )
            return _SUMMARY.read(row) if row else None

    async def mark_in_flight_bg_tasks_interrupted(
        self, completed_at: str
    ) -> int:
        """Called once at startup: any row left in `running` belongs to a
        prior FastAPI process that crashed or was restarted. The
        subprocess is gone (child of the dead parent), so the row is
        garbage — flip it to `interrupted` so the chat doesn't show a
        spinner that will never resolve. Returns rows updated.
        """
        async with self.transaction(write=True) as tx:
            cursor = await tx.execute(
                "UPDATE bg_tasks SET status = 'interrupted', completed_at = ?, "
                "stop_reason = 'server_restart' "
                "WHERE status IN ('running', 'pending')",
                (completed_at,),
            )
            return cursor.rowcount
