"""Settle surviving schedules from committed input and original retirement evidence."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..db.schedules import ScheduleFire
from .submission import SubmissionReceipt, observed_input_receipt

if TYPE_CHECKING:
    from .base import Session, SessionManagerBase


def schedule_admission_replies(manager: SessionManagerBase, delivery_id: str) -> tuple[asyncio.Future, ...]:
    return tuple(reply for owner in manager._session_owners.values() for reply in owner.schedule_replies(delivery_id))


def observed_schedule_receipt(manager: SessionManagerBase, row: dict[str, Any]) -> SubmissionReceipt:
    """Pair the exact saved admission with any verified earlier writer evidence."""
    receipt = observed_input_receipt(row, manager.sessions.get(row["session_id"]))
    if (receipt.accepted and row["execution_owner"] == receipt.request_id
            and row["execution_state"] not in {"pending", "running"}
            and row["execution_generation"] in manager._retired_dispatch_generations):
        return replace(receipt, previous_writer_retired=True)
    return receipt


async def settle_original_fire(
    manager: SessionManagerBase, fire: ScheduleFire, session_id: str, *,
    receipt: SubmissionReceipt | None = None, retired_session: Session | None = None,
) -> bool:
    """Publish from this fire's evidence and report whether its CAS won."""
    db = manager.input_database()
    row = await db.get_source_submission("schedule", fire.delivery_id, session_id=session_id)
    if (row is None or row["request_id"] != fire.request_id or (row["receipt"] or {}).get("accepted") is not True
            or row["payload"]["operation"]["kind"] != "message" or row["execution_state"] in {"pending", "running"}
            or row["execution_owner"] not in {None, fire.request_id}
            or schedule_admission_replies(manager, fire.delivery_id)):
        return False

    if receipt is None or receipt.request_id != fire.request_id:
        receipt = observed_schedule_receipt(manager, row)
    generation = row["execution_generation"]
    retired = (
        receipt.driver_retirement_confirmed
        # Lifecycle joined the captured Session's executions and commands before
        # passing it here. It cannot certify a writer from another generation.
        or generation == manager._dispatch_generation and retired_session is not None
        and manager.sessions.get(session_id) is retired_session
    )

    terminal = row["terminal"]
    if row["execution_state"] == "withdrawn" and row["delivery_state"] == "none" and all(
        native["state"] in {"not_sent", "rejected"} for native in row["native_inputs"]
    ) and (generation is None or row["withdrawn_at"] is not None or row["native_inputs"] or retired):
        # Preparation can commit a terminal alongside proof that no input was sent.
        reason = row["reason_code"]
        if reason is None and terminal is not None and terminal.get("request_id") == fire.request_id:
            reason = terminal.get("code")
        published = await db.settle_schedule_fire(
            fire, completed_at=row["withdrawn_at"],
            outcome="cancelled_before_start" if reason == "cancelled_before_start" else "withdrawn",
            reason=reason,
        )
    elif terminal is not None and row["delivery_state"] != "unknown":
        if not retired or terminal.get("request_id") != fire.request_id or terminal.get("operation") != "message":
            return False
        published = await db.settle_schedule_fire(fire, completed_at=row["terminal_created_at"], outcome=terminal["status"])
    elif row["execution_state"] == "unknown" and retired:
        published = await db.release_unknown_schedule_fire(fire)
    else:
        return False

    session = manager.sessions.get(session_id)
    if session is not None:
        original = session._delivery_receipts.get(fire.delivery_id)
        if original is not None and original.request_id == fire.request_id:
            def forget(_retired: asyncio.Future[None]) -> None:
                if session._delivery_receipts.get(fire.delivery_id) is original:
                    del session._delivery_receipts[fire.delivery_id]

            # Keep the original observation while preparation or a driver drains.
            if original.execution is None or original.execution.driver_state != "pending":
                del session._delivery_receipts[fire.delivery_id]
            else:
                original.execution._driver.add_done_callback(forget)
    return published
