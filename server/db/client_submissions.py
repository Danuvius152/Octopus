"""Durable browser inputs; startup classifies them without replaying work."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import groupby
from typing import TYPE_CHECKING, Any, Literal, cast

from ..execution_inputs import confirmed_execution_from_inputs, saved_context
from ..runtime_record_reads import FACT_COLUMNS, saved_terminal_outcome
from ..schedule_ai import stored_run_at
from ..session_operations import (
    HANDOFF_ADMISSION_CLOSED,
    HandoffHumanScope,
    HandoffIntent,
    HandoffStartReceipt,
    SavedHandoffSelection,
    TicketInstructionIntent,
    TicketPhase,
    TicketSupplementReceipt,
    decode_payload,
    handoff_human_scope,
    handoff_start,
    permits_input_recovery,
    source_submission_client_id,
    ticket_started_native_id,
)
from ..submission_models import (
    NATIVE_INPUT_BACKENDS,
    AcpHistoryInstallation,
    AcpNativeInputEvidence,
    CodexNativeInputEvidence,
    InputRecoveryUnavailable,
    NativeInputEvidence,
    SubmissionConflict,
    bound_execution_input,
    decode_native_input,
    native_input_allows_requeue,
    opening_execution_binding,
    read_acp_history_installation,
    require_acp_history_opening,
)
from .applications import BuildAdmission, require_application_writable
from .base import ConfigurationGuard, DatabaseBase
from .delegation_evidence import record_delegation_admission
from .schedules import (
    SCHEDULE_DEFINITION_FIELDS,
    ScheduleAdmission,
    ScheduleAdmissionInterrupted,
    ScheduleChangedError,
    ScheduleFireOutstanding,
    ScheduleOriginChanged,
)
from .transaction import CommitReceipt, Transaction
from .users import owner_is_available

if TYPE_CHECKING:
    from ..conversation_handoff import HandoffVerification
    from ..database import Database
    from ..knowledge import AdmittedRequest


async def _has_conversation_opening(tx: Transaction, session_id: str, metadata: str | None) -> bool:
    from ..conversation_handoff import (
        ConversationHandoffChanged,
        conversation_handoff_source,
    )

    try:
        bound = conversation_handoff_source(metadata)
    except ConversationHandoffChanged:
        return False
    if bound is not None:
        return bound.session_id != session_id
    # Another tab may have consumed the binding. Only the destination's
    # confirmed human opening survives as evidence, even after a restart.
    row = await tx.fetch_one(
        "SELECT payload FROM client_submissions WHERE session_id=? AND execution_owner=request_id "
        "AND delivery_state='confirmed' AND CASE WHEN json_valid(payload) THEN "
        "json_type(payload,'$.handoff_source')='object' AND json_extract(payload,'$.source')='human' END LIMIT 1",
        (session_id,),
    )
    if row is None:
        return False
    try:
        opening = decode_payload(json.loads(row[0]))
        origin: str = opening["handoff_source"]["session_id"]
        return origin != session_id
    except (ValueError, KeyError, TypeError):
        return False


async def consume_confirmed_conversation_openings(
    tx: Transaction, session_id: str | None = None, request_id: str | None = None,
) -> bool:
    """Release a destination only for its own confirmed opening input."""
    target = "id=? AND " if session_id is not None else ""
    opening = "AND i.request_id=? " if request_id is not None else ""
    consumed = await tx.execute(
        "UPDATE sessions SET fork_metadata=CASE WHEN json_type(fork_metadata,'$.acp_history_unverified')='array' "
        "THEN json_object('acp_history_unverified',json_extract(fork_metadata,'$.acp_history_unverified')) END "
        f"WHERE {target}CASE WHEN json_valid(fork_metadata) "
        "THEN json_extract(fork_metadata,'$.handoff_source.revision') IS NOT NULL END AND EXISTS ("
        "SELECT 1 FROM client_submissions i WHERE i.session_id=sessions.id AND i.execution_owner=i.request_id "
        f"{opening}"
        "AND i.delivery_state='confirmed' AND json_extract(i.payload,'$.source')='human' "
        "AND json_extract(i.payload,'$.handoff_source.revision')=json_extract(sessions.fork_metadata,'$.handoff_source.revision') "
        "AND json_extract(i.payload,'$.handoff_source.session_id')=json_extract(sessions.fork_metadata,'$.handoff_source.session_id'))",
        tuple(value for value in (session_id, request_id) if value is not None),
    )
    return consumed.rowcount > 0

_COLUMNS = ("session_id", "client_id", "payload_sha256", "request_id", "receipt", "payload", "execution_state",
            "execution_owner", "execution_generation", "reason_code", "state_version", "created_at",
            "updated_at", "recovery_of", "dismissed", "execution_boot", "process_group", "delivery_state", "native_inputs",
            "withdrawn_at")

_SELECT = (
    f"SELECT {','.join('i.' + column for column in _COLUMNS)},successor.client_id,{FACT_COLUMNS},m.cost,owner.backend,m.created_at "
    "FROM client_submissions i JOIN sessions owner ON owner.id=i.session_id LEFT JOIN messages m ON m.session_id=i.session_id "
    "AND m.type='result' AND m.terminal_request_id=COALESCE(i.execution_owner,i.request_id) "
    "AND (i.execution_owner IS NULL OR i.execution_owner=i.request_id OR i.delivery_state<>'none') "
    "LEFT JOIN client_submissions successor ON successor.session_id=i.session_id AND successor.recovery_of=i.client_id "
)

_SOURCE_INPUT = ("i.client_id=? AND json_extract(i.payload,'$.source')=? "
                 "AND json_extract(i.payload,'$.delivery_id')=?")


class TicketInstructionConflict(ValueError):
    pass


@dataclass(frozen=True)
class TicketInstructionSettlement:
    supplement: TicketSupplementReceipt | None
    batch_id: str | None

# Only unresolved steer acceptance needs a notice. Accepted evidence stays on
# the original input without requiring the user to dismiss a success notice.
_WITHDRAWN_OR_UNKNOWN = "i.execution_state IN ('withdrawn','unknown')"
_STEERED = "json_extract(i.receipt,'$.disposition')='steered'"
_NATIVE_STEER_NOTICE = (
    f"({_STEERED} AND EXISTS(SELECT 1 FROM json_each(i.native_inputs) "
    "WHERE json_extract(value,'$.kind')='steer' AND json_extract(value,'$.state') IN ('not_sent','unknown'))"
    ")"
)

ACP_INLINE_STEER = (
    "i.execution_owner!=i.request_id AND EXISTS(SELECT 1 FROM json_each(i.native_inputs) AS proof "
    "WHERE json_extract(proof.value,'$.transport')='antigravity-acp' "
    "AND json_extract(proof.value,'$.kind')='steer' "
    "AND json_extract(proof.value,'$.owner_request_id')=i.execution_owner)"
)
ACP_INLINE_TERMINAL_STATE = (
    "CASE i.delivery_state WHEN 'none' THEN 'withdrawn' WHEN 'confirmed' THEN 'done' ELSE 'unknown' END"
)

# Legacy message submissions stored the body without an operation object.
HUMAN_MESSAGE = ("json_extract(i.payload,'$.source')='human' AND "
                 "(json_type(i.payload,'$.operation') IS NULL OR json_extract(i.payload,'$.operation.kind')='message')")
_ADOPTED_BATCH = ("COALESCE(json_extract(i.payload,'$.ticket_batch_update_for'),"
                  "json_extract(i.payload,'$.finish_ticket_batch_for'))")
INDEPENDENT_HUMAN_INPUT = (f"{HUMAN_MESSAGE} AND json_extract(i.receipt,'$.disposition') IS NOT 'steered' "
                           f"AND {_ADOPTED_BATCH} IS NULL")
_BATCH_NOT_REPLACED = (
    "NOT EXISTS (SELECT 1 FROM client_submissions i WHERE i.session_id=client_submissions.session_id "
    f"AND i.rowid>client_submissions.rowid AND {INDEPENDENT_HUMAN_INPUT})"
)
_QUEUED_BATCH_CANDIDATE_FOR = (
    "CASE WHEN i.execution_state='pending' AND json_extract(i.payload,'$.ticket_batch') IS NULL "
    "THEN json_extract(i.payload,'$.ticket_batch_candidate_for') END"
)
# Future candidates are classified in their own turn. They still block
# ordinary handoff, result admission, and close until their scope is known.
_BATCH_MAY_AMEND = (
    "NOT EXISTS (SELECT 1 FROM client_submissions i WHERE i.session_id=client_submissions.session_id "
    f"AND i.rowid>client_submissions.rowid AND {INDEPENDENT_HUMAN_INPUT} "
    f"AND {_QUEUED_BATCH_CANDIDATE_FOR} IS NOT client_submissions.request_id)"
)

_EXECUTION_INPUT_COLUMNS = "i.request_id,i.payload,i.receipt,i.delivery_state,m.seq,m.content,m.tool_input,i.native_inputs"
_EXECUTION_INPUT_MESSAGE = """
    LEFT JOIN messages m ON m.session_id=i.session_id AND m.role='user' AND m.type='text'
      AND CASE WHEN json_valid(m.tool_input) THEN json_extract(m.tool_input,'$.request_context.request_id')=i.request_id ELSE 0 END
"""

# Limit proof ends at the selected instruction. A later uncertain input can
# pause a return without invalidating an already committed acceptance limit.
TICKET_ACCEPTANCE_EVIDENCE = f"""
    WITH acceptance AS (
        SELECT session_id,request_id AS batch_id,NULL AS adopted_id,
               json_extract(payload,'$.ticket_batch_limit_request_id') AS instruction_id, 0 AS is_update
          FROM client_submissions
         WHERE (?1 IS NULL OR session_id=?1) AND (?2 IS NULL OR request_id=?2)
           AND (json_extract(payload,'$.ticket_batch')='finishing' OR json_type(payload,'$.ticket_batch_limit_request_id') IS NOT NULL)
        UNION ALL
        SELECT session_id,json_extract(payload,'$.finish_ticket_batch_for'),request_id,
               COALESCE(json_extract(payload,'$.finish_ticket_batch_instruction_id'),request_id), 0
          FROM client_submissions
         WHERE (?1 IS NULL OR session_id=?1) AND (?2 IS NULL OR json_extract(payload,'$.finish_ticket_batch_for')=?2)
           AND (json_type(payload,'$.finish_ticket_batch_for') IS NOT NULL
             OR json_type(payload,'$.finish_ticket_batch_instruction_id') IS NOT NULL)
        UNION ALL
        SELECT session_id,json_extract(payload,'$.ticket_batch_update_for'),request_id,request_id,1
          FROM client_submissions
         WHERE (?1 IS NULL OR session_id=?1) AND (?2 IS NULL OR json_extract(payload,'$.ticket_batch_update_for')=?2)
           AND json_type(payload,'$.ticket_batch_update_for') IS NOT NULL
    )
    SELECT a.session_id,s.user_id,a.batch_id,a.adopted_id,b.payload,b.receipt,b.execution_owner,
           instruction.request_id,c.request_id,c.payload,c.delivery_state,a.is_update,{_EXECUTION_INPUT_COLUMNS}
      FROM acceptance a JOIN sessions s ON s.id=a.session_id
      LEFT JOIN client_submissions b ON b.session_id=a.session_id AND b.request_id=a.batch_id
      LEFT JOIN client_submissions latest ON latest.session_id=b.session_id
        AND latest.request_id=json_extract(b.payload,'$.ticket_batch_limit_request_id')
      LEFT JOIN client_submissions instruction ON instruction.session_id=b.session_id
        AND instruction.request_id=a.instruction_id AND (a.is_update=1 OR instruction.rowid<=latest.rowid)
      LEFT JOIN client_submissions c ON c.session_id=instruction.session_id AND c.request_id=instruction.execution_owner
        AND c.execution_owner=c.request_id AND c.rowid BETWEEN b.rowid AND instruction.rowid
        AND (a.adopted_id IS NULL OR c.request_id=a.adopted_id)
      LEFT JOIN client_submissions i ON i.session_id=c.session_id AND i.execution_owner=c.request_id AND i.rowid<=instruction.rowid
      {_EXECUTION_INPUT_MESSAGE}
     ORDER BY a.session_id,a.batch_id,a.adopted_id,m.seq,i.rowid
"""


def _check_native_input_update(previous: NativeInputEvidence, evidence: NativeInputEvidence) -> None:
    transitions = {
        "not_sent": {"not_sent", "unknown", "rejected"}, "unknown": {"unknown", "accepted", "rejected"},
        "accepted": {"accepted"}, "rejected": {"rejected"},
    }
    if evidence.state not in transitions[previous.state]:
        raise ValueError("Native input evidence cannot lose a known fact")
    for key in ("version", "transport", "attempt_id", "input_id", "kind", "rpc_id", "thread_id",
                "acceptance_source", "connection_generation"):
        known = getattr(previous, key)
        if known is not None and known != getattr(evidence, key):
            raise ValueError(f"Native input {key} changed within its attempt")
    if isinstance(previous, CodexNativeInputEvidence) and isinstance(evidence, CodexNativeInputEvidence):
        if previous.acknowledged and not evidence.acknowledged:
            raise ValueError("Native compaction acknowledgment cannot be lost")
        if previous.turn_id is not None and previous.turn_id != evidence.turn_id:
            raise ValueError("Native input turn_id changed within its attempt")
        if previous.target_turn_id is not None and previous.target_turn_id != evidence.target_turn_id:
            raise ValueError("Native input target_turn_id changed within its attempt")
    if isinstance(previous, AcpNativeInputEvidence) and isinstance(evidence, AcpNativeInputEvidence):
        if previous.owner_request_id != evidence.owner_request_id:
            raise ValueError("ACP input owner_request_id changed within its attempt")
        if previous.stop_reason is not None and previous.stop_reason != evidence.stop_reason:
            raise ValueError("ACP input stop_reason changed within its attempt")
        if previous.write_order is not None and previous.write_order != evidence.write_order:
            raise ValueError("ACP input write order changed within its attempt")
        if previous.response_error_code is not None and previous.response_error_code != evidence.response_error_code:
            raise ValueError("ACP input error response changed within its attempt")
        if previous.rpc_id is not None and previous.steer_contract != evidence.steer_contract:
            raise ValueError("ACP input steering contract changed within its attempt")


async def _confirm_acp_history_members(
    tx: Transaction, session_id: str, owner: str, attempt: str, root: str,
    members: dict[str, AcpHistoryInstallation],
) -> None:
    original = await tx.fetch_one(
        "SELECT native_inputs FROM client_submissions WHERE session_id=? AND request_id=?",
        (session_id, owner),
    )
    if original is None:
        raise ValueError("ACP history observation lost its opening input")
    openings = [decode_native_input(item) for item in json.loads(original[0])]
    for request_id, expected in members.items():
        row = await tx.fetch_one(
            "SELECT payload,native_inputs FROM client_submissions "
            "WHERE session_id=? AND request_id=? AND execution_owner=?",
            (session_id, request_id, owner),
        )
        if (row is None or expected.attempt_id != attempt or expected.native_session_id != root
                or expected.owner_request_id != owner):
            raise ValueError("ACP history observation lost its original member")
        entries = [decode_native_input(item) for item in json.loads(row[1])]
        saved = read_acp_history_installation(row[0], entries)
        confirmed = expected.model_copy(update={"state": "confirmed"})
        if saved == confirmed:
            continue
        member = next((item for item in entries if isinstance(item, AcpNativeInputEvidence)
                       and confirmed.matches(item)), None)
        if saved != expected or member is None:
            raise ValueError("ACP history observation no longer matches its original write")
        require_acp_history_opening(expected, member, openings)
        await tx.execute(
        "UPDATE client_submissions SET payload=json_set(payload,'$.acp_history_installation.state','confirmed'),"
        "state_version=state_version+1,updated_at=? WHERE session_id=? AND request_id=?",
        (datetime.now(UTC).isoformat(), session_id, request_id),
        )


def _decode_input_fields(
    payload: str | None, receipt: str | None, native_inputs: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[NativeInputEvidence]]:
    """Decode the shared ledger columns for receipts and execution members."""
    fields = decode_payload(json.loads(payload)) if payload is not None else None
    accepted = json.loads(receipt) if receipt is not None else None
    entries = [decode_native_input(item) for item in json.loads(native_inputs)]
    return fields, accepted, entries


def _submission(row) -> dict[str, Any]:
    boundary = len(_COLUMNS) + 1
    result = dict(zip((*_COLUMNS, "recovered_by"), row[:boundary], strict=True))
    terminal = row[boundary:-2]
    result["terminal"] = saved_terminal_outcome(terminal, row[-2]) if terminal[0] is not None else None
    result["terminal_created_at"] = row[-1] if result["terminal"] is not None else None
    raw_payload = result["payload"]
    result["payload"], result["receipt"], entries = _decode_input_fields(
        raw_payload, result["receipt"], result["native_inputs"],
    )
    if raw_payload is not None and "acp_history_installation" in result["payload"]:
        try:
            read_acp_history_installation(raw_payload, entries)
        except ValueError:
            # A damaged installation observation does not alter the original
            # delivery facts used by admission and ordinary cold resume.
            result["payload"].pop("acp_history_installation")
    result["native_inputs"] = [item.model_dump() for item in entries]
    return result


def _only_quiet_delivery(row: dict[str, Any], quiet: set[tuple[str, str]]) -> bool:
    if (not quiet or row["execution_state"] != "unknown" or row["delivery_state"] != "unknown"
            or row["reason_code"] != "input_acceptance_unknown"):
        return False
    unresolved = [item for item in row["native_inputs"] if item["state"] == "unknown"
                  or item["kind"] == "steer" and item["state"] == "not_sent"]
    return bool(unresolved) and all(
        item["state"] == "unknown" and (row["request_id"], item["attempt_id"]) in quiet for item in unresolved
    )


def _input_with_message(row) -> dict[str, Any]:
    payload, receipt, entries = _decode_input_fields(row[1], row[2], row[7])
    return {
        "request_id": row[0], "payload": payload, "receipt": receipt, "delivery_state": row[3],
        "seq": row[4], "content": json.loads(row[5]) if row[5] is not None else None,
        "tool_input": json.loads(row[6]) if row[6] is not None else None,
        "native_inputs": [item.model_dump() for item in entries],
    }


def _execution_snapshot(original: dict[str, Any], owner: str | None, rows) -> dict[str, Any]:
    inputs = [_input_with_message(row) for row in rows]
    request_id = original["request_id"]
    primary = [item for item in inputs if item["request_id"] == request_id]
    return {"original": original, "owner": owner, "primary": primary[0] if len(primary) == 1 else None,
            "inputs": [item for item in inputs if item["request_id"] != request_id]}


def verify_ticket_acceptance_evidence(rows) -> None:
    """Check the carrier and confirmed message for each batch amendment."""
    try:
        for (session_id, root_id, adopted_id), members in groupby(rows, key=lambda row: (row[0], row[2], row[3])):
            group = list(members)
            (_, user_id, _, _, raw_root, raw_receipt, execution_owner, instruction_id,
             carrier_id, raw_carrier, delivery, is_update) = group[0][:12]
            root, receipt = decode_payload(json.loads(raw_root)), json.loads(raw_receipt)
            origin = saved_context(session_id, {"request_id": root_id, "payload": root})
            states = {"registered", "finishing", "stopped"} if is_update else {"finishing", "stopped"}
            if (root.get("source") != "human" or root["operation"]["kind"] != "message"
                    or root.get("ticket_batch") not in states or execution_owner != root_id
                    or receipt.get("accepted") is not True or receipt.get("disposition") != "accepted"
                    or origin is None or origin.origin.user_id != user_id):
                raise ValueError("Invalid original ticket batch")
            if carrier_id is None:
                raise ValueError("Missing carrier for ticket acceptance")
            original = {"request_id": carrier_id, "execution_owner": carrier_id, "delivery_state": delivery,
                        "payload": decode_payload(json.loads(raw_carrier))}
            snapshot = _execution_snapshot(original, user_id, (row[12:] for row in group))
            execution = confirmed_execution_from_inputs(session_id, snapshot, require_terminal=False)
            if execution is None:
                raise ValueError("Unconfirmed ticket acceptance input")
            if execution.original.origin != origin.origin and (execution.primary is None or execution.adopted_for != root_id):
                raise ValueError("The acceptance carrier belongs to a different request")
            if adopted_id is not None and (adopted_id == root_id or execution.adopted_for != root_id
                                          or execution.primary is None):
                raise ValueError("The adopted input has no distinct human carrier")
            if instruction_id == carrier_id:
                matched = execution.primary is not None and (is_update or not execution.progress_only)
            else:
                matched = any(edit.reference.request_id == instruction_id for _, edit in execution.steers)
            if not matched:
                raise ValueError("Unconfirmed ticket acceptance instruction")
    except (AttributeError, KeyError, ValueError, TypeError):
        raise RuntimeError("Primary database contains an invalid ticket acceptance limit") from None


async def _withdraw_unsent_handoff(tx: Transaction, session_id: str, request_id: str, reason: str) -> str | None:
    """Seal the first writer and restore the previous history in one commit."""
    row = await tx.fetch_one(
        "SELECT json_extract(i.payload,'$.previous_native_id'),s.claude_session_id,i.native_inputs "
        "FROM client_submissions i JOIN sessions s ON s.id=i.session_id WHERE i.session_id=? AND i.request_id=? "
        "AND json_extract(i.payload,'$.source')='handoff' AND json_extract(i.payload,'$.handoff_backend')=s.backend "
        "AND json_extract(i.payload,'$.fresh_native_id') IS NULL "
        "AND json_extract(i.payload,'$.handoff_start') IS NULL AND s.fork_needs_replay=0 "
        "AND i.delivery_state='none' AND i.execution_state IN ('pending','running') "
        "AND (i.execution_state='pending' OR s.backend='claude-code' OR json_array_length(i.native_inputs)>0) "
        "AND NOT EXISTS(SELECT 1 FROM json_each(i.native_inputs) "
        "WHERE json_extract(value,'$.state') NOT IN ('not_sent','rejected'))",
        (session_id, request_id),
    )
    if row is None:
        return None
    previous, current, raw_evidence = row
    if not isinstance(previous, str) or not previous:
        return None
    message = await tx.fetch_one(
        "SELECT seq FROM messages WHERE session_id=? AND role='user' AND type='text' "
        "AND CASE WHEN json_valid(tool_input) THEN json_extract(tool_input,'$.request_context.source')='handoff' "
        "AND json_extract(tool_input,'$.request_context.request_id')=? ELSE 0 END",
        (session_id, request_id),
    )
    if current != previous:
        if message is None or (current is not None and not any(
                item.get("thread_id") == current for item in json.loads(raw_evidence))):
            return None
        await tx.execute("UPDATE sessions SET claude_session_id=?,context_state=NULL WHERE id=?", (previous, session_id))
    if message is not None:
        await tx.execute(
            "UPDATE messages SET tool_input=json_set(tool_input,'$.handoff_withdrawn',json('true')) "
            "WHERE session_id=? AND seq=?", (session_id, message[0]),
        )
    await tx.execute(
        "UPDATE client_submissions SET execution_state='withdrawn',reason_code=?,"
        "payload=CASE WHEN json_extract(payload,'$.handoff_intent.state') IN ('pending_validation','validated','activated') "
        "THEN json_set(payload,'$.handoff_intent.state','withdrawn','$.handoff_intent.reason',?) ELSE payload END,"
        "state_version=state_version+1,updated_at=? WHERE session_id=? AND request_id=?",
        (reason, reason, datetime.now(UTC).isoformat(), session_id, request_id),
    )
    return previous


async def _ticket_batch_stage(tx: Transaction, session_id: str, origin_id: str,
                              opening_request_id: str | None) -> tuple[str, TicketPhase] | None:
    rows = await tx.fetch_all(
        "SELECT i.request_id,i.payload,i.delivery_state,i.execution_state FROM client_submissions i "
        "WHERE i.session_id=:session AND json_extract(i.payload,'$.source')='handoff' "
        "AND i.rowid>(SELECT b.rowid FROM client_submissions b WHERE b.session_id=:session AND b.request_id=:batch) "
        "AND (:opening IS NULL OR i.request_id=:opening) ORDER BY i.rowid DESC",
        {"session": session_id, "batch": origin_id, "opening": opening_request_id},
    )
    for request_id, raw, delivery, execution in rows:
        payload = decode_payload(json.loads(raw))
        started = ticket_started_native_id(payload)
        if not started and delivery != "unknown" and execution != "unknown":
            continue
        context = saved_context(session_id, {"request_id": request_id, "payload": payload})
        if context is None:
            return None
        if context.origin.session_id == session_id and context.origin.request_id == origin_id:
            if not started:
                return None
            return request_id, "final_acceptance" if payload.get("handoff_phase") == "final_acceptance" else "ticket"
    if opening_request_id is not None:
        return None
    return origin_id, "ticket"


async def ticket_review_stage(tx: Transaction, caller: AdmittedRequest) -> str | None:
    """Resolve the ticket from the captured caller and committed Owner facts."""
    active, origin = caller.reference, caller.context.origin
    if (active.session_id, active.user_id) != (origin.session_id, origin.user_id):
        return None
    original = await tx.fetch_one(
        "SELECT 1 FROM client_submissions WHERE session_id=? AND request_id=? "
        "AND json_extract(payload,'$.ticket_batch') IN ('registered','finishing') "
        f"AND {_BATCH_NOT_REPLACED}", (origin.session_id, origin.request_id),
    )
    if original is None:
        return None
    request = await tx.fetch_one(
        "SELECT json_extract(i.payload,'$.source'), s.backend FROM client_submissions i JOIN sessions s ON s.id=i.session_id "
        "WHERE i.session_id=? AND i.request_id=? AND i.execution_state='running' AND i.execution_owner=i.request_id",
        (active.session_id, active.request_id),
    )
    if request is None:
        return None
    # The Owner installs a claimed steer in the live context before its ACP
    # writer reserves an RPC. Claim and receipt already identify that input.
    if request[1] == "antigravity-cli" and await tx.fetch_one(
        "SELECT 1 FROM client_submissions WHERE session_id=? AND execution_owner=? AND request_id!=execution_owner "
        "AND json_extract(receipt,'$.disposition')='steered' AND delivery_state!='confirmed' LIMIT 1",
        (active.session_id, active.request_id),
    ) is not None:
        return None
    stage = await _ticket_batch_stage(tx, origin.session_id, origin.request_id,
                                     active.request_id if request[0] == "handoff" else None)
    return stage[0] if stage is not None and stage[1] == "ticket" else None


class ClientSubmissionsMixin(DatabaseBase):
    async def verify_ticket_acceptance_limits(self, session_id: str | None = None) -> None:
        async with self.transaction(write=False) as tx:
            verify_ticket_acceptance_evidence(await tx.fetch_all(TICKET_ACCEPTANCE_EVIDENCE, (session_id, None)))

    async def register_ticket_batch(self, session_id: str, origin_id: str) -> bool:
        async with self.transaction(write=True) as tx:
            updated = await tx.execute(
                "UPDATE client_submissions AS i SET payload=json_set(payload,'$.ticket_batch','registered') "
                f"WHERE session_id=? AND request_id=? AND {INDEPENDENT_HUMAN_INPUT} "
                "AND COALESCE(json_extract(payload,'$.ticket_batch'),'registered')='registered'",
                (session_id, origin_id),
            )
            return updated.rowcount == 1

    async def ticket_batch_state(self, session_id: str, origin_id: str, *, transaction: Transaction | None = None) -> str | None:
        async with (self.transaction(write=False) if transaction is None else nullcontext(transaction)) as tx:
            row = await tx.fetch_one(
                "SELECT json_extract(payload,'$.ticket_batch') FROM client_submissions i "
                f"WHERE session_id=? AND request_id=? AND {INDEPENDENT_HUMAN_INPUT}",
                (session_id, origin_id),
            )
            return row[0] if row else None

    async def ticket_batch_stage(self, session_id: str, origin_id: str, *,
                                 opening_request_id: str | None = None) -> tuple[str, TicketPhase] | None:
        """Follow the accepted boundary even if its native history had to be replayed."""
        async with self.transaction(write=False) as tx:
            return await _ticket_batch_stage(tx, session_id, origin_id, opening_request_id)

    async def ticket_review_stage(self, caller: AdmittedRequest) -> str | None:
        async with self.transaction(write=False) as tx:
            return await ticket_review_stage(tx, caller)

    async def finish_ticket_batch(self, session_id: str, origin_id: str, state: Literal["registered", "finishing"]) -> bool:
        """Close a batch from a verified stage, after any human supplement settles."""
        async with self.transaction(write=True) as tx:
            updated = await tx.execute(
                "UPDATE client_submissions SET payload=json_set(payload,'$.ticket_batch','stopped') "
                "WHERE session_id=? AND request_id=? AND json_extract(payload,'$.ticket_batch')=? "
                f"AND {_BATCH_NOT_REPLACED}", (session_id, origin_id, state),
            )
            return updated.rowcount == 1

    async def stop_ticket_batch(self, session_id: str, origin_id: str) -> bool:
        """Check the original batch is still current in the same write transaction."""
        async with self.transaction(write=True) as tx:
            updated = await tx.execute(
                "UPDATE client_submissions SET payload=json_set(payload,'$.ticket_batch','stopped') "
                "WHERE session_id=? AND request_id=? AND json_extract(payload,'$.ticket_batch') IN ('finishing','registered') "
                f"AND ({_BATCH_NOT_REPLACED} OR request_id=(SELECT CASE "
                "WHEN i.execution_state IN ('pending','running') AND json_extract(i.payload,'$.ticket_batch') IS NULL "
                "THEN json_extract(i.payload,'$.ticket_batch_candidate_for') END FROM client_submissions i "
                f"WHERE i.session_id=client_submissions.session_id AND {INDEPENDENT_HUMAN_INPUT} "
                "ORDER BY i.rowid DESC LIMIT 1))",
                (session_id, origin_id),
            )
            return updated.rowcount == 1

    async def ticket_input_has_joined_batch(self, session_id: str, request_id: str) -> bool:
        """Work captured before adoption cannot return as independent work afterward."""
        async with self.transaction(write=False) as tx:
            row = await tx.fetch_one(
                "SELECT 1 FROM client_submissions i WHERE session_id=? AND request_id=? "
                f"AND {_ADOPTED_BATCH} IS NOT NULL", (session_id, request_id),
            )
            return row is not None

    async def has_pending_ticket_limit(self, session_id: str, origin_id: str) -> bool:
        async with self.transaction(write=False) as tx:
            return await tx.fetch_one(
                "SELECT 1 FROM client_submissions WHERE session_id=? AND execution_state='running' "
                "AND json_extract(payload,'$.ticket_instruction_intent.batch_id')=? "
                "AND json_extract(payload,'$.ticket_instruction_intent.kind')='limit' "
                "AND json_extract(payload,'$.ticket_instruction_intent.state')='pending_confirmation' LIMIT 1",
                (session_id, origin_id),
            ) is not None

    async def register_ticket_instruction(self, session_id: str, intent: TicketInstructionIntent, *, generation: str,
                                          require_live: Callable[[], None]) -> None:
        async with self.transaction(write=True, before_commit=require_live) as tx:
            require_live()
            state = await self.ticket_batch_state(session_id, intent.batch_id, transaction=tx)
            if state not in {"registered", "finishing"}:
                raise ValueError("The original ticket batch is no longer current")
            updated = await tx.execute(
                "UPDATE client_submissions SET payload=json_set(payload,'$.ticket_instruction_intent',json(?)),"
                "state_version=state_version+1,updated_at=? WHERE session_id=? AND request_id=? "
                "AND execution_owner=request_id AND execution_state='running' AND execution_generation=? "
                "AND json_extract(payload,'$.ticket_instruction_intent') IS NULL",
                (intent.model_dump_json(), datetime.now(UTC).isoformat(), session_id, intent.source.request_id, generation),
            )
            if updated.rowcount != 1:
                raise ValueError("The current input already has a different ticket instruction")

    async def settle_ticket_instruction(self, tx: Transaction, session_id: str, request_id: str, *,
                                        status: str | None, attempt_id: str | None, generation: str | None,
                                        committed: bool) -> TicketInstructionSettlement | None:
        row = await tx.fetch_one(
            "SELECT payload,execution_state,execution_generation FROM client_submissions WHERE session_id=? AND request_id=? "
            "AND json_extract(payload,'$.ticket_instruction_intent') IS NOT NULL",
            (session_id, request_id),
        )
        if row is None:
            return None
        payload = decode_payload(json.loads(row[0]))
        intent = TicketInstructionIntent.model_validate(payload["ticket_instruction_intent"])
        if (intent.source.request_id != request_id or attempt_id is None or not generation or row[2] != generation
                or committed and intent.terminal_attempt_id != attempt_id
                or committed != (intent.state != "pending_confirmation")):
            raise TicketInstructionConflict("terminal record conflict")
        if not committed:
            reason = await self._apply_pending_ticket_instruction(
                tx, session_id, payload, intent, status=status,
                owns_execution=row[1] == "running" and intent.source.attempt_id == attempt_id,
            )
            intent = intent.model_copy(update={"state": "discarded" if reason else "applied", "reason": reason,
                                             "terminal_attempt_id": attempt_id})
            await tx.execute(
                "UPDATE client_submissions SET payload=json_set(payload,'$.ticket_instruction_intent',json(?)) "
                "WHERE session_id=? AND request_id=?", (intent.model_dump_json(), session_id, request_id),
            )
        applied = intent.state == "applied"
        batch_id = intent.batch_id if applied and await self.ticket_batch_state(
            session_id, intent.batch_id, transaction=tx,
        ) in {"registered", "finishing"} else None
        return TicketInstructionSettlement(intent.supplement_receipt(payload), batch_id)

    async def _apply_pending_ticket_instruction(self, tx: Transaction, session_id: str, payload: dict[str, Any],
                                                intent: TicketInstructionIntent, *, status: str | None,
                                                owns_execution: bool) -> str | None:
        from ..mcp_identity import work_is_open
        from ..sessions.handoff import confirmed_batch_amendment

        if status != "success":
            return "execution_interrupted" if status == "interrupted" else "execution_failed"
        if not owns_execution or not work_is_open(payload.get("work_id")):
            return "execution_changed"
        request_id = intent.source.request_id
        snapshot = await self.execution_context_inputs(session_id, request_id, transaction=tx)
        if snapshot is None or not await owner_is_available(tx, snapshot["owner"]):
            return "authorization_changed"
        if (TicketInstructionIntent.scope_digest(payload["knowledge"]) != intent.scope_sha256
                or await self.ticket_batch_state(session_id, intent.batch_id, transaction=tx) not in {"registered", "finishing"}):
            return "authorization_changed"
        human = confirmed_execution_from_inputs(session_id, snapshot, require_terminal=False)
        if human is None or not bound_execution_input(snapshot["original"], intent.source, "start", "accepted"):
            return "input_unconfirmed"
        primary = intent.input_id == request_id
        if primary:
            member = human.primary
        else:
            inline = next((item for item in snapshot["inputs"] if item["request_id"] == intent.input_id), None)
            if inline is None or not bound_execution_input(inline, intent.source, "steer", "accepted"):
                return "input_unconfirmed"
            member = next((item for item in human.steers if item[1].reference.request_id == intent.input_id), None)
        if member is None or member[1].context.trusted_request != intent.message:
            return "input_unconfirmed"
        candidate = payload.get("ticket_batch_candidate_for") == intent.batch_id
        if intent.kind == "limit":
            if not candidate and (human.original.origin.session_id, human.original.origin.request_id) != (session_id, intent.batch_id):
                return "authorization_changed"
            if primary and human.progress_only:
                return "input_classification_changed"
        elif not candidate or not primary:
            return "authorization_changed"
        original = await tx.fetch_one("SELECT payload FROM client_submissions WHERE session_id=? AND request_id=?",
                                      (session_id, intent.batch_id))
        origin = saved_context(session_id, {"request_id": intent.batch_id, "payload": decode_payload(json.loads(original[0]))}) if original else None
        if (origin is None or origin.origin.user_id != snapshot["owner"]
                or not await confirmed_batch_amendment(cast("Database", self), origin, request_id, tx)):
            return "authorization_changed"
        # A changed batch may refuse after the shared SQL has amended the
        # carrier. Keep those writes inside the same all-or-nothing boundary.
        await tx.execute("SAVEPOINT apply_ticket_instruction")
        try:
            if intent.kind == "limit":
                await self.limit_ticket_batch(session_id, intent.batch_id, request_id, intent.input_id,
                                              adopt_input=candidate and human.adopted_for is None, transaction=tx)
                # Preserve this carrier's effective choice after a later turn
                # advances the batch's latest limit.
                await tx.execute(
                    "UPDATE client_submissions SET payload=json_set(payload,'$.settled_ticket_limit_instruction_id',?) "
                    "WHERE session_id=? AND request_id=?", (intent.input_id, session_id, request_id),
                )
            else:
                await self.adopt_ticket_batch_update(session_id, intent.batch_id, request_id,
                                                     progress_only=intent.kind == "progress", transaction=tx)
        except ValueError:
            await tx.execute("ROLLBACK TO apply_ticket_instruction")
            await tx.execute("RELEASE apply_ticket_instruction")
            return "authorization_changed"
        await tx.execute("RELEASE apply_ticket_instruction")
        return None

    async def adopt_ticket_batch_update(self, session_id: str, origin_id: str, request_id: str, *, progress_only: bool,
                                        transaction: Transaction | None = None) -> str:
        patch: dict[str, str | bool] = {"ticket_batch_update_for": origin_id}
        if progress_only:
            patch["ticket_batch_progress_only"] = True
        async with (self.transaction(write=True) if transaction is None else nullcontext(transaction)) as tx:
            adopted = await tx.execute(
                "UPDATE client_submissions SET payload=json_patch(payload,?) "
                "WHERE session_id=? AND request_id=? AND execution_state='running' AND execution_owner=request_id "
                "AND json_extract(payload,'$.ticket_batch_candidate_for')=? "
                "AND json_extract(payload,'$.ticket_batch') IS NULL "
                "AND json_extract(payload,'$.finish_ticket_batch_for') IS NULL "
                "AND (json_extract(payload,'$.ticket_batch_update_for') IS NULL "
                "OR COALESCE(json_extract(payload,'$.ticket_batch_progress_only'),0)=?)",
                (json.dumps(patch), session_id, request_id, origin_id, progress_only),
            )
            original = await tx.fetch_one(
                "SELECT json_extract(payload,'$.ticket_batch') FROM client_submissions WHERE session_id=? AND request_id=? "
                f"AND json_extract(payload,'$.ticket_batch') IN ('registered','finishing') AND {_BATCH_MAY_AMEND}",
                (session_id, origin_id),
            )
            if adopted.rowcount != 1 or original is None:
                raise ValueError("The original ticket batch cannot adopt this human update")
            verify_ticket_acceptance_evidence(await tx.fetch_all(TICKET_ACCEPTANCE_EVIDENCE, (session_id, origin_id)))
            return original[0]

    async def limit_ticket_batch(self, session_id: str, origin_id: str, carrier_id: str, instruction_id: str,
                                 *, adopt_input: bool, transaction: Transaction | None = None) -> None:
        """Commit the narrower state and its original human input in one write."""
        async with (self.transaction(write=True) if transaction is None else nullcontext(transaction)) as tx:
            if await tx.fetch_one(
                "SELECT 1 FROM client_submissions batch "
                "JOIN client_submissions latest ON latest.session_id=batch.session_id "
                "AND latest.request_id=json_extract(batch.payload,'$.ticket_batch_limit_request_id') "
                "JOIN client_submissions selected ON selected.session_id=batch.session_id AND selected.request_id=? "
                "WHERE batch.session_id=? AND batch.request_id=? AND selected.rowid<latest.rowid",
                (instruction_id, session_id, origin_id),
            ) is not None:
                raise ValueError("The ticket batch already follows a newer human instruction")
            adopted = await tx.execute(
                "UPDATE client_submissions SET payload=json_set(payload,'$.finish_ticket_batch_for',?,"
                "'$.finish_ticket_batch_instruction_id',?) "
                "WHERE session_id=? AND request_id=? AND execution_state='running' AND execution_owner=request_id "
                "AND json_extract(payload,'$.ticket_batch_candidate_for')=? "
                "AND json_extract(payload,'$.ticket_batch') IS NULL "
                "AND ((? AND json_extract(payload,'$.finish_ticket_batch_for') IS NULL) "
                "OR json_extract(payload,'$.finish_ticket_batch_for')=?)",
                (origin_id, instruction_id, session_id, carrier_id, origin_id, adopt_input, origin_id),
            )
            if adopt_input and adopted.rowcount != 1:
                raise ValueError("This human input cannot narrow the original ticket batch")
            updated = await tx.execute(
                "UPDATE client_submissions SET payload=json_set(payload,'$.ticket_batch','finishing',"
                "'$.ticket_batch_limit_request_id',?) WHERE session_id=? AND request_id=? "
                "AND json_extract(payload,'$.ticket_batch') IN ('registered','finishing') "
                f"AND {_BATCH_MAY_AMEND}", (instruction_id, session_id, origin_id),
            )
            if updated.rowcount != 1:
                raise ValueError("The original ticket batch is no longer current")
            verify_ticket_acceptance_evidence(await tx.fetch_all(TICKET_ACCEPTANCE_EVIDENCE, (session_id, origin_id)))

    async def conflicting_handoff(self, session_id: str, batch_request_id: str,
                                  parent_request_id: str, native_id: str | None, *,
                                  proposing_from_opening: bool = False, activating: str | None = None) -> str | None:
        """Block replay within the batch or native history after the Owner checks writer retirement."""
        async with self.transaction(write=False) as tx:
            row = await tx.fetch_one(
                """
                SELECT json_extract(i.payload,'$.delivery_id') FROM client_submissions i
                LEFT JOIN client_submissions origin ON origin.session_id=i.session_id AND origin.request_id=:batch_id
                    AND json_extract(origin.payload,'$.ticket_batch')='registered'
                WHERE i.session_id=:session_id AND json_extract(i.payload,'$.source')='handoff'
                    AND i.request_id IS NOT :activating
                    AND NOT (:proposing AND i.request_id=:parent_id AND i.execution_state='running')
                    AND NOT (i.execution_state='withdrawn' AND i.delivery_state='none'
                        AND json_extract(i.payload,'$.fresh_native_id') IS NULL
                        AND json_extract(i.payload,'$.handoff_start') IS NULL
                        AND NOT EXISTS (SELECT 1 FROM json_each(i.native_inputs)
                            WHERE json_extract(value,'$.state') IN ('unknown','accepted')))
                    AND (json_extract(i.payload,'$.handoff_from')=:parent_id
                        OR (i.execution_state IN ('pending','running') AND json_extract(i.payload,'$.fresh_native_id') IS NULL)
                        OR ((i.delivery_state='unknown' OR (i.execution_state='unknown'
                            AND json_extract(i.payload,'$.fresh_native_id') IS NULL))
                            AND NOT (origin.rowid IS NOT NULL AND i.rowid<origin.rowid AND :native_id IS NOT NULL
                                AND json_extract(i.payload,'$.previous_native_id') IS NOT :native_id
                                AND json_extract(i.payload,'$.fresh_native_id') IS NOT :native_id
                                AND NOT EXISTS (SELECT 1 FROM json_each(i.native_inputs)
                                    WHERE json_extract(value,'$.thread_id')=:native_id)
                                AND EXISTS (SELECT 1 FROM messages m WHERE m.session_id=i.session_id
                                    AND m.terminal_request_id=i.request_id)))
                        OR (json_extract(i.payload,'$.previous_native_id')=:native_id
                            AND json_extract(i.payload,'$.fresh_native_id') IS NOT NULL))
                ORDER BY i.rowid DESC LIMIT 1
                """, {"batch_id": batch_request_id, "session_id": session_id, "parent_id": parent_request_id,
                      "native_id": native_id, "activating": activating, "proposing": proposing_from_opening},
            )
            return row[0] if row else None

    async def handoff_human_executions(self, session_id: str, origin_id: str, *,
                                       before_handoff: str | None = None,
                                       amending: str | None = None,
                                       proposing_from: tuple[str, frozenset[str]] | None = None,
                                       transaction: Transaction | None = None) -> list[str] | None:
        """Locate confirmed human updates from the batch origin to its active or replayed boundary."""
        async with (self.transaction(write=False) if transaction is None else nullcontext(transaction)) as tx:
            origin = await tx.fetch_one("SELECT rowid FROM client_submissions i WHERE session_id=? AND request_id=? "
                                       f"AND {INDEPENDENT_HUMAN_INPUT}", (session_id, origin_id))
            if origin is None:
                return None
            cutoff = None
            if before_handoff is not None:
                boundary = await tx.fetch_one(
                    "SELECT rowid FROM client_submissions WHERE session_id=? AND request_id=? "
                    "AND COALESCE(json_extract(payload,'$.fresh_native_id'),"
                    "json_extract(payload,'$.handoff_start.native_session_id')) IS NOT NULL",
                    (session_id, before_handoff),
                )
                if boundary is None or boundary[0] <= origin[0]:
                    return None
                cutoff = boundary[0]
            later = await tx.fetch_all(
                "SELECT request_id,json_extract(receipt,'$.disposition'),execution_owner,delivery_state,execution_state,"
                f"{_ADOPTED_BATCH},json_extract(payload,'$.ticket_batch_candidate_for') "
                f"FROM client_submissions i WHERE session_id=:session AND rowid>:origin AND {HUMAN_MESSAGE} "
                "AND (:cutoff IS NULL OR rowid<:cutoff) "
                f"AND (:amending IS NULL OR ({_QUEUED_BATCH_CANDIDATE_FOR}) IS NOT :batch) ORDER BY rowid",
                {"session": session_id, "origin": origin[0], "cutoff": cutoff, "amending": amending, "batch": origin_id})
            carriers = {origin_id: None}
            for request_id, disposition, owner, delivery, state, adopted_for, candidate_for in later:
                if adopted_for == origin_id or (request_id == amending and candidate_for == origin_id and state == "running"):
                    carriers[request_id] = None
                    continue
                if disposition != "steered":
                    return None
                if state == "withdrawn" and delivery == "none":
                    continue
                # An unaccepted steer can requeue and run as its own human input.
                pending = (proposing_from is not None and owner == proposing_from[0] and request_id in proposing_from[1]
                           and delivery in {"unknown", "confirmed"} and state == "running")
                if delivery != "confirmed" and not pending or not owner or owner == request_id:
                    return None
                carriers[owner] = None
            return list(carriers)

    async def validate_handoff_intent(self, session_id: str, request_id: str, intent: HandoffIntent,
                                      scope: HandoffHumanScope) -> bool:
        confirmed = intent.model_copy(update={"state": "validated"})
        selections = {key: [clause.model_dump(exclude_defaults=True) for clause in clauses] for key, clauses in scope.items()}
        async with self.transaction(write=True) as tx:
            changed = await tx.execute(
                "UPDATE client_submissions SET payload=json_set(payload,'$.handoff_intent',json(?),"
                "'$.handoff_human_scope',json(?)) WHERE session_id=? AND request_id=? AND execution_state='pending' "
                "AND json_extract(payload,'$.handoff_intent.state')='pending_validation'",
                (confirmed.model_dump_json(), json.dumps(selections, ensure_ascii=False), session_id, request_id),
            )
            return changed.rowcount == 1

    async def saved_handoff_human_scope(self, session_id: str, origin_id: str, *, advancing: bool = False,
                                       through_handoff: str | None = None) -> dict[str, SavedHandoffSelection]:
        """Read confirmed selections and expiry evidence for the Owner to check against the source."""
        async with self.transaction(write=False) as tx:
            rows = await tx.fetch_all(
                "SELECT i.payload FROM client_submissions i "
                "WHERE i.session_id=:session AND json_extract(i.payload,'$.source')='handoff' "
                "AND i.rowid>(SELECT o.rowid FROM client_submissions o WHERE o.session_id=i.session_id AND o.request_id=:origin) "
                "AND (:through IS NULL OR i.rowid<=(SELECT b.rowid FROM client_submissions b "
                "WHERE b.session_id=i.session_id AND b.request_id=:through)) "
                "AND COALESCE(json_extract(i.payload,'$.fresh_native_id'),"
                "json_extract(i.payload,'$.handoff_start.native_session_id')) IS NOT NULL ORDER BY i.rowid",
                {"session": session_id, "origin": origin_id, "through": through_handoff})
            decisions: dict[str, SavedHandoffSelection] = {}
            for index, (payload,) in enumerate(rows):
                next_expired = advancing or index < len(rows) - 1
                for request_id, clauses in handoff_human_scope(decode_payload(json.loads(payload))).items():
                    decisions[request_id] = SavedHandoffSelection(clauses, next_expired)
            return decisions

    async def record_handoff_start(self, session_id: str, user_id: str | None, handoff_id: str,
                                   request_id: str, attempt_id: str, generation: str, *,
                                   require_live: Callable[[], None]) -> dict[str, Any]:
        async with self.transaction(write=True, before_commit=require_live) as tx:
            require_live()
            row = await self._get_client_submission(tx, session_id, f"handoff:{handoff_id}")
            session = await tx.fetch_one("SELECT claude_session_id,user_id,backend FROM sessions WHERE id=?", (session_id,))
            if (row is None or session is None or session[1] != user_id or session[2] != "antigravity-cli"
                    or row["request_id"] != request_id or row["execution_owner"] != request_id
                    or row["execution_generation"] != generation or row["execution_state"] != "running"
                    or not await owner_is_available(tx, user_id)):
                raise ValueError("The handoff no longer belongs to the current execution")
            payload = row["payload"]
            native_id = session[0]
            if (payload["source"] != "handoff" or payload["delivery_id"] != handoff_id
                    or not native_id or native_id == payload["previous_native_id"]):
                raise ValueError("The handoff has no distinct fresh native session")
            binding = opening_execution_binding(row, attempt_id, native_id)
            if binding is None:
                raise ValueError("The handoff has not entered its native input path")
            evidence = (bound_execution_input(row, binding, "start", "unknown")
                        or bound_execution_input(row, binding, "start", "accepted"))
            if evidence is None:
                raise ValueError("The handoff has no matching native input")
            receipt = HandoffStartReceipt(**binding.model_dump(), handoff_id=handoff_id, rpc_id=evidence["rpc_id"])
            previous = handoff_start(payload)
            if previous is not None and previous != receipt:
                raise ValueError("The handoff was already started by a different execution")
            if previous is None:
                await tx.execute(
                    "UPDATE client_submissions SET payload=json_set(payload,'$.handoff_start',json(?)),"
                    "state_version=state_version+1,updated_at=? WHERE session_id=? AND request_id=?",
                    (receipt.model_dump_json(), datetime.now(UTC).isoformat(), session_id, request_id),
                )
                payload["handoff_start"] = receipt.model_dump()
            return row

    async def record_input_history(self, session_id: str, request_id: str, attempt_id: str,
                                   generation: str, backend: str, native_id: str | None,
                                   may_have_run: bool, *, require_live: ConfigurationGuard | None = None,
                                   replay_opening: AcpNativeInputEvidence | None = None,
                                   members: dict[str, AcpHistoryInstallation] | None = None) -> tuple[str, str | None] | None:
        """Commit original input and replay consumption together, returning the installed replay binding."""
        installed = None
        from ..fork_helpers import consumed_fork_metadata
        async with self.configuration_write(require_live) as tx:
            if require_live is not None:
                require_live.check()
            row = await tx.fetch_one(
                "SELECT i.execution_generation,i.execution_owner,i.native_inputs,"
                "s.backend,s.claude_session_id,s.fork_needs_replay,s.fork_metadata,"
                "json_extract(i.payload,'$.previous_native_id'),json_extract(i.payload,'$.fresh_native_id'),i.execution_state, "
                "json_type(i.payload,'$.handoff_source')='object',i.delivery_state "
                "FROM client_submissions i JOIN sessions s ON s.id=i.session_id WHERE i.session_id=? AND i.request_id=?",
                (session_id, request_id))
            if row is None or row[0] != generation or row[1] != request_id or row[3] != backend:
                raise ValueError("Input history lost its original execution binding")
            handoff = row[7] is not None
            conversation_opening = bool(row[10]) and backend == "claude-code"
            if (handoff or conversation_opening) and row[9] == "withdrawn":
                if native_id is None and not may_have_run:
                    return None  # Original retirement repeats the already committed unsent evidence.
                raise ValueError("The original ticket handoff was withdrawn before sending" if handoff
                                 else "The original conversation opening was withdrawn before sending")
            if (not row[5] and not handoff and not conversation_opening) or (handoff and row[8] is not None):
                return None
            if conversation_opening and row[11] == "confirmed":
                return None
            if backend in NATIVE_INPUT_BACKENDS.values() and native_id is None and not may_have_run:
                # Retirement only knows the in-memory write boundary. The native
                # recorder owns any durable send intent and its rejection.
                return None
            if native_id is not None:
                if handoff and native_id == row[7]:
                    raise ValueError("Ticket handoff reused its original native history")
                if not may_have_run or row[4] is not None and row[4] != native_id:
                    raise ValueError("Input history identity changed")
                entries = [decode_native_input(item) for item in json.loads(row[2])]
                if replay_opening is not None:
                    # The RPC response survives Stop independently. During overlap only
                    # the matching installation can upgrade it to accepted.
                    if (require_live is None or replay_opening not in entries
                            or replay_opening.kind != "start" or replay_opening.state != "unknown"
                            or replay_opening.stop_reason in (None, "cancelled")
                            or (replay_opening.input_id, replay_opening.attempt_id, replay_opening.thread_id)
                            != (request_id, attempt_id, native_id)):
                        raise ValueError("Replay lost its original ACP opening response")
                    accepted = replay_opening.model_copy(update={
                        "state": "accepted", "acceptance_source": "prompt_response",
                    })
                    entries[entries.index(replay_opening)] = accepted
                    await tx.execute(
                        "UPDATE client_submissions SET native_inputs=? WHERE session_id=? AND request_id=?",
                        (json.dumps([item.model_dump() for item in entries]), session_id, request_id),
                    )
                if backend in NATIVE_INPUT_BACKENDS.values() and not any(
                        NATIVE_INPUT_BACKENDS[item.transport] == backend and item.attempt_id == attempt_id
                        and item.thread_id == native_id and item.kind == "start" and item.state == "accepted"
                        for item in entries):
                    raise ValueError("Installed input has no matching native start")
                if members:
                    await _confirm_acp_history_members(tx, session_id, request_id, attempt_id, native_id, members)
                if handoff:
                    await tx.execute("UPDATE sessions SET claude_session_id=? WHERE id=?", (native_id, session_id))
                    await tx.execute("UPDATE client_submissions SET payload=json_set(payload,'$.fresh_native_id',?) "
                                     "WHERE session_id=? AND request_id=?", (native_id, session_id, request_id))
                elif row[5]:
                    installed = native_id, consumed_fork_metadata(row[6])
                    await tx.execute("UPDATE sessions SET claude_session_id=?,fork_needs_replay=0,fork_metadata=?, "
                                     "rewind_device=NULL,rewind_inode=NULL,app_device=NULL,app_inode=NULL WHERE id=?",
                        (*installed, session_id))
            delivery = "confirmed" if native_id else "unknown" if may_have_run else "none"
            await tx.execute(
                "UPDATE client_submissions SET delivery_state=?,reason_code=?,state_version=state_version+1,updated_at=? "
                "WHERE session_id=? AND request_id=?",
                (delivery, "input_history_unconfirmed" if delivery == "unknown" else None,
                 datetime.now(UTC).isoformat(), session_id, request_id))
        return installed

    async def confirm_acp_history_members(
        self, session_id: str, root: str, after_seq: int | None, observed: dict[str, AcpHistoryInstallation], *,
        require_current: ConfigurationGuard, handoff: HandoffVerification | None = None,
    ) -> set[str]:
        from .sessions import _read_acp_history_members

        confirmed: set[str] = set()
        updated = None
        async with self.configuration_write(require_current) as tx:
            require_current.check()
            if handoff is not None:
                await handoff.recheck(tx)
            async with tx.optional_read(0.2) as expired:
                members = await _read_acp_history_members(tx, session_id, root, after_seq, expired)
            if members is None:
                return confirmed
            for input_id, expected in observed.items():
                member = members.get(input_id)
                if member is None or not member.retained or not member.response_observed:
                    continue
                if member.installation == expected:
                    await _confirm_acp_history_members(tx, session_id, member.owner, expected.attempt_id,
                                                       root, {input_id: expected})
                    confirmed.add(input_id)
                elif member.installation == expected.model_copy(update={"state": "confirmed"}):
                    confirmed.add(input_id)
            if handoff is not None and confirmed:
                updated = await handoff.after_confirmation(tx)
        if handoff is not None and updated is not None:
            handoff.snapshot = updated
        return confirmed

    async def record_live_handoff_input_group(
        self, session_id: str, owner: str, attempt: str, root: str, generation: str,
        members: dict[str, AcpHistoryInstallation], *, require_live: ConfigurationGuard,
    ) -> None:
        async with self.configuration_write(require_live) as tx:
            require_live.check()
            opening = await tx.fetch_one(
                "SELECT 1 FROM client_submissions i JOIN sessions s ON s.id=i.session_id "
                "WHERE i.session_id=? AND i.request_id=? AND i.execution_owner=i.request_id "
                "AND i.execution_generation=? AND i.execution_state='running' "
                "AND s.backend='antigravity-cli' AND s.claude_session_id=? "
                "AND json_extract(i.payload,'$.source')='handoff'",
                (session_id, owner, generation, root),
            )
            if opening is None:
                raise ValueError("ACP history observation lost its original handoff opening")
            await _confirm_acp_history_members(tx, session_id, owner, attempt, root, members)

    async def record_handoff_history_observation(
        self, session_id: str, request_id: str, root: str, unverified: list[str], *,
        require_current: Callable[[], None],
    ) -> None:
        async with self.transaction(write=True, before_commit=require_current) as tx:
            require_current()
            await tx.execute(
                "UPDATE client_submissions SET payload=json_set(payload,'$.acp_history_unverified',json(?)) "
                "WHERE session_id=? AND request_id=? AND execution_owner=request_id AND execution_state='running' "
                "AND json_extract(payload,'$.source')='handoff' AND json_extract(payload,'$.previous_native_id')=?",
                (json.dumps(unverified), session_id, request_id, root),
            )

    async def record_native_input(self, session_id: str, request_id: str, evidence: NativeInputEvidence,
                                  *, process_group: int | None = None,
                                  execution_identity: tuple[str, str] | None = None,
                                  only_if_reserved: bool = False,
                                  history: AcpHistoryInstallation | None = None) -> None:
        """Commit protocol evidence on its original submission before business I/O.

        A later provider terminal does not settle an unknown input. Old records
        have no native facts; local write/drain confirmation is never upgraded.
        A pre-write cleanup with only_if_reserved preserves an existing unsent
        record when cancellation wins before the possible-send commit.
        """
        evidence = decode_native_input(evidence.model_dump())
        if only_if_reserved and (not isinstance(evidence, AcpNativeInputEvidence)
                                 or evidence.state != "rejected" or evidence.has_response):
            raise ValueError("Conditional reservation cleanup requires a local ACP rejection")
        async with self.transaction(write=True) as tx:
            row = await tx.fetch_one(
                "SELECT native_inputs,execution_state,EXISTS(SELECT 1 FROM messages m "
                "WHERE m.session_id=i.session_id AND m.terminal_request_id=COALESCE(i.execution_owner,i.request_id)),"
                "i.payload,s.backend,i.execution_owner FROM client_submissions i JOIN sessions s ON s.id=i.session_id "
                "WHERE i.session_id=? AND i.request_id=?",
                (session_id, request_id),
            )
            if row is None:
                raise ValueError("Native input has no original submission")
            if evidence.input_id != request_id:
                raise ValueError("Native input identity does not match its submission")
            backend = NATIVE_INPUT_BACKENDS[evidence.transport]
            if row[4] != backend:
                raise ValueError("Native input transport does not match the session backend")
            payload = decode_payload(json.loads(row[3]))
            operation = payload["operation"]
            if (operation["kind"] == "compact") != (evidence.kind == "compact"):
                raise ValueError("Native evidence kind does not match its original operation")
            entries = [decode_native_input(item) for item in json.loads(row[0])]
            previous = next((item for item in entries if item.attempt_id == evidence.attempt_id), None)
            old_history = read_acp_history_installation(row[3], entries)
            if isinstance(evidence, AcpNativeInputEvidence):
                evidence_owner = evidence.owner_request_id or request_id
                if execution_identity != (evidence_owner, evidence.attempt_id):
                    raise ValueError("ACP input does not match its captured execution owner and attempt")
                if previous is None and evidence.state != "not_sent":
                    raise ValueError("ACP input requires its original unsent reservation")
                recording_send = evidence.state == "not_sent" or evidence.is_send_marker
                preparing_opening = row[1] == "pending" and evidence.kind != "steer" and row[5] is None
                if recording_send and row[5] != evidence_owner and not preparing_opening:
                    raise ValueError("ACP input does not match the submission execution owner")
                if only_if_reserved and previous is not None and previous.state == "not_sent":
                    # Cancellation before the reservation committed leaves
                    # the original unsent fact sufficient.
                    _check_native_input_update(previous, evidence)
                    return
            if row[1] == "pending" and (evidence.state != "not_sent" or entries and previous is None and any(
                    item.state not in {"not_sent", "rejected"} or item.kind != "steer" for item in entries)):
                raise ValueError("A pending submission only accepts its initial unsent native input")
            late_acp_response = isinstance(evidence, AcpNativeInputEvidence) and evidence.has_response
            if (late_acp_response and isinstance(previous, AcpNativeInputEvidence)
                    and evidence.state == "unknown" and previous.state in {"accepted", "rejected"}):
                # Save a response without replacing independent delivery proof.
                evidence = decode_native_input(evidence.model_dump() | {
                    "state": previous.state, "acceptance_source": previous.acceptance_source,
                })
            if row[1] not in {"pending", "running"} and (
                    previous is None or previous.state not in {"unknown", "accepted", "rejected"}
                    or (evidence.state not in {"accepted", "rejected"} and not late_acp_response)):
                raise ValueError("A closed submission only accepts proof of its existing native input")
            if evidence.thread_id is not None:
                if evidence.thread_id == payload.get("previous_native_id"):
                    raise ValueError("Ticket handoff reused its original native thread")
                # Persist history association with input evidence, before a
                # business frame can outrun the Owner's session_started event.
                updated = await tx.execute(
                    "UPDATE sessions SET claude_session_id=? WHERE id=? AND backend=? "
                    "AND (claude_session_id IS NULL OR claude_session_id=?)",
                    (evidence.thread_id, session_id, backend, evidence.thread_id),
                )
                if updated.rowcount != 1:
                    raise ValueError("Native history no longer belongs to this session")
            if process_group is not None:
                await tx.execute("UPDATE client_submissions SET process_group=? WHERE session_id=? AND request_id=?",
                                 (process_group, session_id, request_id))
            if previous is not None:
                _check_native_input_update(previous, evidence)
                entries = [evidence if item.attempt_id == evidence.attempt_id else item for item in entries]
            else:
                entries.append(evidence)
            if history is not None:
                if (history.state != "unknown" or not history.matches(evidence)
                        or not evidence.is_send_marker
                        or (old_history is not None and old_history != history and not all(
                            isinstance(item, AcpNativeInputEvidence) and item.state == "rejected" and not item.has_response
                            for item in entries if old_history.matches(item)
                        ))):
                    raise ValueError("History commitment lost its original pending ACP input")
                await tx.execute(
                    "UPDATE client_submissions SET payload=json_set(payload,'$.acp_history_installation',json(?)) "
                    "WHERE session_id=? AND request_id=?", (history.model_dump_json(), session_id, request_id),
                )
            elif old_history is not None:
                if (old_history.attempt_id == evidence.attempt_id and evidence.state == "rejected"
                        and old_history.state == "unknown"):
                    await tx.execute(
                        "UPDATE client_submissions SET payload=json_remove(payload,'$.acp_history_installation') "
                        "WHERE session_id=? AND request_id=?", (session_id, request_id),
                    )
                elif not any(old_history.matches(item) for item in entries):
                    raise ValueError("ACP input update would invalidate its history installation")
            if payload.get("source") == "handoff" and evidence.kind == "start" and evidence.state == "accepted":
                receipt = handoff_start(payload)
                if receipt is not None and (not isinstance(evidence, AcpNativeInputEvidence)
                        or (evidence.input_id, evidence.attempt_id, evidence.connection_generation, evidence.thread_id, evidence.rpc_id)
                        != (receipt.request_id, receipt.attempt_id, receipt.connection_generation, receipt.native_session_id, receipt.rpc_id)):
                    raise ValueError("Native input does not match the saved handoff start receipt")
                await tx.execute("UPDATE client_submissions SET payload=json_set(payload,'$.fresh_native_id',?) "
                                 "WHERE session_id=? AND request_id=? AND json_extract(payload,'$.fresh_native_id') IS NULL",
                                 (evidence.thread_id, session_id, request_id))
            uncertain = any(item.state == "unknown" for item in entries)
            delivery = "unknown" if uncertain else "confirmed" if any(item.state == "accepted" for item in entries) else "none"
            # Observation can settle input uncertainty after Stop. It cannot
            # reopen execution or replace the already committed outcome.
            state = row[1]
            acp_inline = (isinstance(evidence, AcpNativeInputEvidence) and evidence.kind == "steer"
                          and row[5] == evidence.owner_request_id)
            if not uncertain:
                if row[2] and (state != "running" or acp_inline):
                    state = "done" if delivery == "confirmed" else "withdrawn"
                elif acp_inline and state == "unknown" and delivery == "none":
                    state = "withdrawn"
            await tx.execute(
                "UPDATE client_submissions SET native_inputs=?,delivery_state=?,execution_state=?,"
                "reason_code=CASE WHEN ?='pending' OR (?='withdrawn' AND withdrawn_at IS NOT NULL) "
                "THEN reason_code ELSE ? END,state_version=state_version+1,updated_at=? "
                "WHERE session_id=? AND request_id=?",
                (json.dumps([item.model_dump() for item in entries]), delivery, state, state, state,
                 "input_acceptance_unknown" if uncertain else None, datetime.now(UTC).isoformat(), session_id, request_id),
            )

    async def requeue_unaccepted_input(
        self, session_id: str, request_id: str, *, reason_code: str | None = None,
        waiting_steers: tuple[str, ...] = (), carrier: tuple[str, str] | None = None, local_seq: int | None = None,
        preserve_steered: bool = False,
    ) -> bool:
        """Release the original claim and convert any unwritten capacity overflow together."""
        async with self.transaction(write=True) as tx:
            row = await tx.fetch_one(
                "SELECT native_inputs,execution_state,execution_owner,execution_generation,delivery_state,"
                "json_extract(payload,'$.knowledge') FROM client_submissions WHERE session_id=? AND request_id=?",
                (session_id, request_id),
            )
            if row is None:
                raise ValueError("The original native input no longer exists")
            inputs = [decode_native_input(item) for item in json.loads(row[0])]
            if row[1] != "running" or not all(native_input_allows_requeue(item) for item in inputs):
                return False
            if carrier is not None and row[2:4] != carrier:
                return False
            if local_seq is not None:
                # Claude stores the message before the local send marker. Only
                # the original writer's no-write proof can release that marker.
                if carrier is None or inputs or row[4] not in {"none", "unknown"} or not row[5]:
                    return False
                owner = await tx.fetch_one("SELECT user_id FROM sessions WHERE id=?", (session_id,))
                if owner is None or not await owner_is_available(tx, owner[0]):
                    return False
                restored = await tx.execute(
                    "UPDATE messages SET tool_input=json_set(tool_input,'$.request_context.knowledge',json(?)) "
                    "WHERE session_id=? AND seq=? AND role='user' AND type='text' "
                    "AND json_extract(tool_input,'$.request_context.request_id')=?",
                    (row[5], session_id, local_seq, request_id),
                )
                if restored.rowcount != 1:
                    raise ValueError("The original local input message no longer matches its writer")
            elif row[4] != "none":
                return False
            now = datetime.now(UTC).isoformat()
            # Queue eligibility is visible immediately. Preserve the original
            # build or batch ownership until an independent claim commits.
            await tx.execute(
                "UPDATE client_submissions SET execution_state='pending',execution_owner=NULL,delivery_state='none',reason_code=?,"
                "receipt=CASE WHEN ? THEN receipt ELSE json_set(receipt,'$.disposition','accepted') END,"
                "state_version=state_version+1,updated_at=? WHERE session_id=? AND request_id=?",
                (reason_code or ("steer_requeued" if preserve_steered else None), preserve_steered, now, session_id, request_id),
            )
            if waiting_steers:
                await self.requeue_waiting_steers(session_id, waiting_steers, transaction=tx, reason_code=reason_code,
                                                  preserve_steered=preserve_steered)
            return True

    async def requeue_waiting_steers(
        self, session_id: str, request_ids: tuple[str, ...], *,
        transaction: Transaction | None = None, reason_code: str | None = None, preserve_steered: bool = False,
    ) -> None:
        async with (self.transaction(write=True) if transaction is None else nullcontext(transaction)) as tx:
            converted = await tx.execute(
                "UPDATE client_submissions SET reason_code=?,receipt=CASE WHEN ? THEN receipt "
                "ELSE json_set(receipt,'$.disposition','accepted') END,"
                "state_version=state_version+1,updated_at=? WHERE session_id=? "
                "AND request_id IN (SELECT value FROM json_each(?)) AND execution_state='pending' "
                "AND execution_owner IS NULL AND delivery_state='none' AND native_inputs='[]' "
                "AND json_extract(receipt,'$.disposition')='steered'",
                (reason_code or ("steer_requeued" if preserve_steered else None), preserve_steered,
                 datetime.now(UTC).isoformat(), session_id, json.dumps(request_ids)),
            )
            if converted.rowcount != len(request_ids):
                raise ValueError("The queued inputs no longer match the original unwritten steers")

    async def get_source_submission(self, source: str, delivery_id: str, *, session_id: str | None = None) -> dict[str, Any] | None:
        """Resolve the committed source identity, including its original target."""
        async with self.transaction(write=False) as tx:
            row = await tx.fetch_one(
                _SELECT + "WHERE " + _SOURCE_INPUT
                + (" AND i.session_id=?" if session_id is not None else ""),
                (source_submission_client_id(source, delivery_id), source, delivery_id,
                 *((session_id,) if session_id is not None else ())),
            )
            return _submission(row) if row else None

    async def get_submission_for_request(self, session_id: str, request_id: str, *,
                                         transaction: Transaction | None = None) -> dict[str, Any] | None:
        async with (self.transaction(write=False) if transaction is None else nullcontext(transaction)) as tx:
            row = await tx.fetch_one(
                _SELECT + "WHERE i.session_id=? AND i.request_id=?",
                (session_id, request_id),
            )
            return _submission(row) if row else None

    async def requeued_steer_reasons(self, session_id: str, request_ids: tuple[str, ...]) -> dict[str, str | None]:
        """Confirm the inputs released to ordinary dispatch by the original Owner."""
        async with self.transaction(write=False, lock_timeout=5.0) as tx:
            rows = await tx.fetch_all(
                "SELECT request_id,reason_code FROM client_submissions WHERE session_id=? "
                "AND request_id IN (SELECT value FROM json_each(?)) AND execution_state='pending' "
                "AND execution_owner IS NULL AND delivery_state='none' AND (json_extract(receipt,'$.disposition')='accepted' "
                "OR (json_extract(receipt,'$.disposition')='steered' "
                "AND reason_code IN ('steer_requeued','steer_pending_limit','steer_retention_limit')))",
                (session_id, json.dumps(request_ids)),
            )
        return dict(rows)

    async def ended_queue_inputs(self, session_id: str, request_ids: tuple[str, ...]) -> tuple[set[str], set[str]]:
        """Return retained IDs and confirmed unsent withdrawals in one read."""
        async with self.transaction(write=False, lock_timeout=5.0) as tx:
            rows = await tx.fetch_all(
                "SELECT request_id,execution_state,CASE WHEN execution_state='withdrawn' THEN native_inputs END "
                "FROM client_submissions WHERE session_id=? "
                "AND request_id IN (SELECT value FROM json_each(?)) AND (execution_state IN ('pending','running') "
                "OR (execution_state='withdrawn' AND delivery_state='none' "
                "AND (execution_owner IS NULL OR execution_owner=request_id)))",
                (session_id, json.dumps(request_ids)),
            )
        retained: set[str] = set()
        unsent: set[str] = set()
        for key, state, raw in rows:
            if state != "withdrawn":
                retained.add(key)
                continue
            # Requeued steers retain their original rejection evidence.
            try:
                inputs = [decode_native_input(item) for item in json.loads(raw)]
            except (ValueError, TypeError, RecursionError):
                continue
            if all(item.input_id == key and native_input_allows_requeue(item) for item in inputs):
                unsent.add(key)
        return retained, unsent

    async def settle_ended_queued_steers(
        self, session_id: str, request_ids: tuple[str, ...],
        *, preparation: tuple[str, str] | None = None,
    ) -> dict[str, str | None]:
        """Reconcile unwritten steers after the original preparation and writer have stopped."""
        scope = (
            "session_id=? AND request_id IN (SELECT value FROM json_each(?)) "
            "AND delivery_state='none' AND native_inputs='[]' AND json_extract(receipt,'$.disposition')='steered'"
        )
        parameters = (session_id, json.dumps(request_ids))
        async with self.transaction(write=True, lock_timeout=5.0) as tx:
            # The original Owner's cancellation can commit before it removes
            # the queue entry. Preserve that withdrawal and its reason.
            withdrawn: dict[str, str | None] = {}
            if request_ids:
                await tx.execute(
                    "UPDATE client_submissions SET execution_state='withdrawn',reason_code='session_owner_ended',"
                    f"state_version=state_version+1,updated_at=? WHERE {scope} "
                    "AND execution_state='pending' AND execution_owner IS NULL",
                    (datetime.now(UTC).isoformat(), *parameters),
                )
                withdrawn.update(await tx.fetch_all(
                    f"SELECT request_id,reason_code FROM client_submissions WHERE {scope} "
                    "AND execution_state='withdrawn' AND (execution_owner IS NULL OR execution_owner=request_id)",
                    parameters,
                ))
            if preparation is not None:
                request_id, carrier = preparation
                state = await self.complete_client_submission(
                    session_id, request_id, owner=carrier, state="withdrawn",
                    reason="session_owner_ended", transaction=tx,
                )
                if state == "withdrawn":
                    reason = await tx.fetch_one(
                        "SELECT reason_code FROM client_submissions WHERE session_id=? AND request_id=?",
                        (session_id, request_id),
                    )
                    withdrawn[request_id] = reason[0]
        return withdrawn

    async def execution_context_inputs(self, session_id: str, request_id: str, *,
                                       transaction: Transaction | None = None) -> dict[str, Any] | None:
        """Read one original execution and its exact inline inputs together.

        The execution owner fixes membership; transcript position only orders
        those members. Invalid or missing member evidence stays visible to the
        caller rather than being filtered into an apparently unchanged request.
        """
        async with (self.transaction(write=False) if transaction is None else nullcontext(transaction)) as tx:
            original = await tx.fetch_one(
                _SELECT + "WHERE i.session_id=? AND i.request_id=?", (session_id, request_id),
            )
            owner = await tx.fetch_one("SELECT user_id FROM sessions WHERE id=?", (session_id,))
            if original is None or owner is None:
                return None
            rows = await tx.fetch_all(
                f"SELECT {_EXECUTION_INPUT_COLUMNS} FROM client_submissions i {_EXECUTION_INPUT_MESSAGE} "
                "WHERE i.session_id=? AND i.execution_owner=? ORDER BY m.seq,i.rowid",
                (session_id, request_id),
            )
            return _execution_snapshot(_submission(original), owner[0], rows)

    async def get_client_submission(self, session_id: str, client_id: str, *,
                                    for_display: bool = False) -> dict[str, Any] | None:
        async with self.transaction(write=False) as tx:
            return await self._get_client_submission(tx, session_id, client_id, for_display=for_display)

    async def _get_client_submission(self, tx: Transaction, session_id: str, client_id: str, *,
                                     for_display: bool = False) -> dict[str, Any] | None:
        raw = await tx.fetch_one(
            _SELECT + "WHERE i.session_id=? AND i.client_id=?",
            (session_id, client_id),
        )
        row = _submission(raw) if raw else None
        if for_display and row and row["reason_code"] == "input_acceptance_unknown" and row["terminal"]:
            from .sessions import acp_quiet_deliveries

            if _only_quiet_delivery(row, await acp_quiet_deliveries(tx, session_id)):
                row["quiet_delivery"] = True
        return row

    async def close_handoff_admission(self, session_id: str, user_id: str | None, client_id: str) -> dict[str, Any] | None:
        """Observe the exact input or close its unused ID in the admission ledger."""
        async with self.transaction(write=True) as tx:
            target = await tx.fetch_one(
                "SELECT fork_metadata FROM sessions WHERE id=? AND user_id IS ?",
                (session_id, user_id),
            )
            if target is None or not await owner_is_available(tx, user_id):
                return None
            original = await self._get_client_submission(tx, session_id, client_id, for_display=True)
            if original is not None or not await _has_conversation_opening(tx, session_id, target[0]):
                return original
            now = datetime.now(UTC).isoformat()
            receipt = {"accepted": False, "code": HANDOFF_ADMISSION_CLOSED,
                       "message": "The original submission was closed before admission. Review your draft before sending."}
            # The refusal has no input payload or execution. Admission uses
            # the same unique key and must return this fact if it arrives later.
            await tx.execute(
                "INSERT INTO client_submissions (session_id,client_id,payload_sha256,request_id,receipt,execution_state,"
                "reason_code,created_at,updated_at) VALUES (?,?,?,?,?,'withdrawn',?,?,?)",
                (session_id, client_id, "", uuid.uuid4().hex, json.dumps(receipt), HANDOFF_ADMISSION_CLOSED, now, now),
            )
            return await self._get_client_submission(tx, session_id, client_id)

    async def admit_client_submission(self, session_id: str, client_id: str, payload_sha256: str,
                                      request_id: str, *, payload: dict, receipt: dict,
                                      recovery_of: str | None = None,
                                      schedule: ScheduleAdmission | None = None, new_session: dict | None = None,
                                      superseded_handoff: tuple[str, str] | None = None,
                                      handoff_withdrawal: CommitReceipt | None = None,
                                      reason_code: str | None = None,
                                      require_live: Callable[[], None] | None = None,
                                      check_handoff: Callable[[Transaction], Awaitable[None]] | None = None,
                                      build: BuildAdmission | None = None,
                                      ) -> tuple[bool, dict[str, Any]]:
        """Commit the complete input and its acceptance in the same operation.

        The SessionOwner checks live admission before entering this transaction.
        No dispatch or source acknowledgment precedes its commit.
        """
        owner_task = asyncio.current_task() if schedule is not None else None

        def validate_commit() -> None:
            if require_live is not None:
                require_live()
            if schedule is not None:
                if owner_task is not None and owner_task.cancelling():
                    raise ScheduleAdmissionInterrupted("Schedule admission was interrupted before commit")
                # An existing receipt is evidence of a previous admission.
                # Only a new input needs the current target and token lifetime.
                if existing is None:
                    schedule.validate_admission()

        guard = validate_commit if schedule is not None or require_live is not None else None
        async with self.transaction(
            write=True, before_commit=guard,
            before_begin=build.check_directory if build is not None else None,
        ) as tx:
            now = datetime.now(UTC).isoformat()
            existing = await self._get_client_submission(tx, session_id, client_id)
            if existing is not None:
                if schedule is not None and not schedule.matches_input(existing):
                    raise SubmissionConflict("This submission identity belongs to another input")
                return False, existing
            if check_handoff is not None:
                await check_handoff(tx)
            if payload.get("work_id") is not None and payload.get("source") == "delegation":
                # Share the original round's durable seal, even if admission
                # checked its process-local lease before waiting for this writer.
                work = await tx.fetch_one(
                    "SELECT delegation_state,parent_session_id,user_id FROM sessions WHERE id=? AND origin='delegation'",
                    (session_id,),
                )
                if work is not None and work[0] is not None:
                    current = json.loads(work[0])
                    if current["work_id"] != payload["work_id"] or current["state"] != "running":
                        raise ValueError("Delegation work is closed")
                    if payload.get("delivery_id") is None and receipt.get("accepted") is True:
                        from ..knowledge import decode_owned

                        # Round selection and child deletion can both remove
                        # this binding. Keep the start with its direct caller.
                        context = decode_owned(current.get("knowledge_context"))
                        if context is not None:
                            caller = context.return_binding.reference
                            if (caller.session_id, caller.user_id) == work[1:]:
                                if current.get("human_caller") is True:
                                    payload["delegation_human"] = True
                                else:
                                    await record_delegation_admission(tx, caller, session_id, payload["work_id"])
            await require_application_writable(tx, session_id)
            if build is not None:
                await build.verify(tx, session_id)
            if schedule is not None:
                if not schedule.matches_input({"request_id": request_id, "payload": payload}):
                    raise SubmissionConflict("This input does not match the original schedule fire")
                await self._prepare_schedule_admission(tx, session_id, client_id, schedule, new_session)
            if new_session is not None:
                from .sessions import insert_session

                await insert_session(tx, new_session)
            if recovery_of:
                original = await self._get_client_submission(tx, session_id, recovery_of)
                if (original is None or original["payload"] is None
                        or not permits_input_recovery(original["payload"])
                        or decode_payload(payload)["operation"]["kind"] != "message"
                        or original["execution_state"] != "withdrawn" or original["dismissed"]
                        or original["terminal"] is not None and not (
                            original["delivery_state"] == "none"
                            and (original["native_inputs"] or original["payload"].get("handoff_source"))
                        )):
                    raise InputRecoveryUnavailable("This input is not available for recovery. Review its current status.")
                if original["recovered_by"]:
                    raise InputRecoveryUnavailable("This input has already been resubmitted. Review the new request.")
            restored_handoff_history = None
            if superseded_handoff is not None:
                handoff_id, batch_id = superseded_handoff
                restored_handoff_history = await _withdraw_unsent_handoff(tx, session_id, handoff_id, "withdrawn")
                if restored_handoff_history is not None:
                    tx.receipt = handoff_withdrawal
                    payload = {**payload, "ticket_batch_candidate_for": batch_id}
            cursor = await tx.execute(
                "INSERT INTO client_submissions "
                "(session_id,client_id,payload_sha256,request_id,payload,receipt,execution_state,created_at,updated_at,recovery_of,reason_code) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (session_id, client_id, payload_sha256, request_id,
                 json.dumps(payload, ensure_ascii=False), json.dumps(receipt, ensure_ascii=False),
                 "pending", now, now, recovery_of, reason_code),
            )
            created = cursor.rowcount == 1
            if created and decode_payload(payload)["operation"]["kind"] == "message":
                await tx.execute(
                    "UPDATE applications SET status='building',error=NULL,updated_at=? "
                    "WHERE session_id=? AND deletion IS NULL AND EXISTS ("
                    "SELECT 1 FROM sessions s WHERE s.id=applications.session_id "
                    "AND s.user_id IS applications.user_id AND (s.app_id IS NULL OR s.app_id=applications.id))",
                    (now, session_id),
                )
            row = await self._get_client_submission(tx, session_id, client_id)
            assert row is not None
            if restored_handoff_history is not None:
                row["restored_handoff_history"] = restored_handoff_history
            if schedule is not None:
                fire = schedule.fire
                if schedule.definition["run_at"] is not None:
                    await tx.execute("DELETE FROM schedules WHERE id=?", (fire.schedule_id,))
                else:
                    await tx.execute(
                        "UPDATE schedules SET active_fire_id=?, active_request_id=?, active_session_id=?, active_fired_at=? "
                        "WHERE id=?",
                        (fire.fire_id, fire.request_id, session_id, fire.fired_at, fire.schedule_id),
                    )
            return created, row

    async def _prepare_schedule_admission(
        self, tx: Transaction, session_id: str, client_id: str,
        admission: ScheduleAdmission, new_session: dict | None,
    ) -> None:
        """Check the durable identities while holding the input's SQLite writer."""
        definition, fire = admission.definition, admission.fire
        if await tx.fetch_one(
            "SELECT 1 FROM client_submissions i WHERE " + _SOURCE_INPUT,
            (client_id, "schedule", fire.delivery_id),
        ) is not None:
            raise ScheduleChangedError("The original schedule fire was already admitted")
        current = await tx.fetch_one(
            f"SELECT {','.join(SCHEDULE_DEFINITION_FIELDS)},active_fire_id FROM schedules WHERE id=?",
            (fire.schedule_id,),
        )
        if current is None:
            raise ScheduleChangedError("Schedule disappeared before its fire was admitted")
        snapshot = dict(zip((*SCHEDULE_DEFINITION_FIELDS, "active_fire_id"), current, strict=True))
        origin_id = snapshot["origin_session_id"]
        if origin_id != definition["origin_session_id"]:
            raise ScheduleOriginChanged("The schedule was rebound before its fire was admitted")
        if not snapshot["enabled"] or any(snapshot[field] != definition[field] for field in SCHEDULE_DEFINITION_FIELDS):
            raise ScheduleChangedError("Schedule changed before its fire was admitted")
        if snapshot["active_fire_id"] is not None:
            raise ScheduleFireOutstanding("The previous schedule fire is still outstanding")
        run_at = snapshot["run_at"]
        if run_at is not None and stored_run_at(run_at) > datetime.now(UTC):
            raise ScheduleChangedError("The original one-shot time is not due")

        agent_id = snapshot["agent_id"]
        database = cast("Database", self)
        agent_row = await tx.fetch_one(f"SELECT {self._AGENT_COLS} FROM agents a WHERE a.id=?", (agent_id,))
        if agent_row is None:
            raise ScheduleChangedError("The schedule's Agent admission closed")
        agent = database._row_to_agent(agent_row)
        user_id = agent["user_id"]
        if agent["archived"] or agent["deletion_pending"] or not await owner_is_available(tx, user_id):
            raise ScheduleChangedError("The schedule's Agent or account admission closed")
        origin = await tx.fetch_one(
            "SELECT agent_id,user_id,archived,backend,defaults_source,credential_id FROM sessions WHERE id=?", (origin_id,),
        )
        if origin is not None and origin[:2] != (agent_id, user_id):
            raise ScheduleOriginChanged("The schedule origin changed ownership")
        live_origin = origin is not None and not origin[2]
        existing_target = new_session is None and live_origin and session_id == origin_id
        temporary_target = (new_session is not None and not live_origin
                            and (new_session["agent_id"], new_session["user_id"], new_session["backend"])
                            == (agent_id, user_id, agent["backend"]))
        if not (existing_target or temporary_target):
            raise ScheduleChangedError("The schedule's prepared destination is unavailable")

        # A known binding refusal must precede consumption of the date. Actual
        # launch still resolves the credential and checks its current authority.
        from ..credential_bindings import CredentialBindingError
        from ..harness.model_settings import effective_settings

        if new_session is None:
            assert origin is not None
            target = dict(zip(("backend", "defaults_source", "credential_id"), origin[3:], strict=True))
        else:
            target = new_session
        credential_id = effective_settings(target, agent)["credential_id"]
        if credential_id != admission.credential_id:
            raise CredentialBindingError("The schedule's credential binding changed during admission")
        try:
            await database._require_active_credential(tx, user_id, credential_id, target["backend"], use=admission.credential_use)
        except ValueError as error:
            raise CredentialBindingError(str(error)) from error

    async def claim_client_submission(self, session_id: str, request_id: str, owner: str, generation: str) -> bool:
        """Reserve the original input identity; this is not a runtime ACK."""
        async with self.transaction(write=True) as tx:
            from ..execution_identity import boot_identity
            cursor = await tx.execute(
                "SELECT execution_state,execution_generation FROM client_submissions WHERE session_id=? AND request_id=?",
                (session_id, request_id),
            )
            row = await cursor.fetchone()
            if row is None:
                return False
            if row[0] != "pending" and not (row[0] == "running" and row[1] == generation):
                return False
            await tx.execute(
                "UPDATE client_submissions SET execution_state='running',reason_code=NULL,execution_owner=?,execution_generation=?,execution_boot=?,"
                "receipt=CASE WHEN request_id=? AND json_extract(receipt,'$.disposition')='steered' "
                "THEN json_set(receipt,'$.disposition','accepted') ELSE receipt END,"
                "state_version=state_version+1,updated_at=? WHERE session_id=? AND request_id=?",
                (owner, generation, boot_identity(), owner, datetime.now(UTC).isoformat(), session_id, request_id),
            )
            return True

    async def set_steer_delivery(self, session_id: str, request_id: str, *, confirmed: bool) -> bool:
        """Record local frame write/drain, independently of provider processing."""
        async with self.transaction(write=True) as tx:
            if not confirmed:
                owner = await tx.fetch_one("SELECT user_id FROM sessions WHERE id=?", (session_id,))
                if owner is None or not await owner_is_available(tx, owner[0]):
                    return False
            reason = None if confirmed else "steer_delivery_unknown"
            await tx.execute(
                "UPDATE client_submissions SET reason_code=?,delivery_state=?,state_version=state_version+1,updated_at=? "
                "WHERE session_id=? AND request_id=? AND execution_state='running'",
                (reason, "confirmed" if confirmed else "unknown", datetime.now(UTC).isoformat(), session_id, request_id),
            )
            return True

    async def note_submission_process(self, session_id: str, owner: str, group: int) -> None:
        async with self.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE client_submissions SET process_group=? WHERE session_id=? AND execution_owner=? AND execution_state='running'",
                (group, session_id, owner),
            )

    async def withdraw_unsent_steer(self, session_id: str, request_id: str, owner: str, *, reason: str,
                                    transaction: Transaction | None = None) -> str:
        """Return the committed withdrawal reason, including after a lost commit reply."""
        async with (self.transaction(write=True) if transaction is None else nullcontext(transaction)) as tx:
            row = await tx.fetch_one(
                "UPDATE client_submissions SET execution_state='withdrawn',delivery_state='none',"
                "reason_code=?,state_version=state_version+1,updated_at=? "
                "WHERE session_id=? AND request_id=? AND execution_owner=? AND execution_state='running' "
                "AND delivery_state IN ('none','unknown') AND json_array_length(native_inputs)=0 RETURNING reason_code",
                (reason, datetime.now(UTC).isoformat(), session_id, request_id, owner),
            )
            if row is None:
                row = await tx.fetch_one(
                    "SELECT reason_code FROM client_submissions WHERE session_id=? AND request_id=? AND execution_owner=? "
                    "AND execution_state='withdrawn' AND delivery_state='none' AND json_array_length(native_inputs)=0 "
                    "AND reason_code IN ('steer_not_sent','account_unavailable')",
                    (session_id, request_id, owner),
                )
            if row is None:
                raise ValueError("The original unsent steer no longer owns its delivery record")
            return row[0]

    async def uncertain_submission_writers(self, session_id: str) -> list[dict[str, Any]]:
        async with self.transaction(write=False) as tx:
            cursor = await tx.execute(
                _SELECT + "WHERE i.session_id=? AND i.payload IS NOT NULL "
                "AND i.execution_state='unknown' AND i.execution_generation IS NOT NULL", (session_id,),
            )
            return [_submission(row) for row in await cursor.fetchall()]

    async def complete_client_submission(self, session_id: str, request_id: str, *, owner: str,
                                         state: str, reason: str | None = None,
                                         withdrawal: CommitReceipt | None = None,
                                         transaction: Transaction | None = None) -> str | None:
        async with (self.transaction(write=True) if transaction is None else nullcontext(transaction)) as tx:
            row = await tx.fetch_one(
                "UPDATE client_submissions AS i SET execution_state=CASE "
                "WHEN delivery_state='unknown' THEN 'unknown' "
                f"WHEN {ACP_INLINE_STEER} THEN CASE WHEN delivery_state='none' THEN 'withdrawn' "
                "WHEN :state='done' THEN 'done' ELSE 'unknown' END ELSE :state END,"
                "execution_owner=:owner,reason_code=CASE WHEN delivery_state='unknown' THEN reason_code "
                f"WHEN {ACP_INLINE_STEER} AND delivery_state='none' THEN NULL ELSE :reason END,"
                "withdrawn_at=CASE WHEN :state='withdrawn' AND delivery_state='none' "
                "AND json_extract(payload,'$.source')='schedule' THEN :now ELSE withdrawn_at END,"
                "payload=CASE WHEN json_extract(payload,'$.handoff_intent.state') IN ('pending_validation','validated') "
                "THEN json_set(payload,'$.handoff_intent.state','withdrawn','$.handoff_intent.reason',:reason) ELSE payload END,"
                "state_version=state_version+1,updated_at=:now WHERE session_id=:session AND request_id=:request "
                "AND (execution_owner IS NULL OR execution_owner=:owner) "
                f"AND (execution_state IN ('pending','running') OR (execution_state='unknown' AND {ACP_INLINE_STEER})) "
                "RETURNING execution_state,delivery_state",
                {"state": state, "owner": owner, "reason": reason, "now": datetime.now(UTC).isoformat(),
                 "session": session_id, "request": request_id},
            )
            if row is None:
                row = await tx.fetch_one(
                    "SELECT execution_state,delivery_state FROM client_submissions "
                    "WHERE session_id=? AND request_id=? AND execution_owner=?",
                    (session_id, request_id, owner),
                )
            if withdrawal is not None and row is not None and row[0] == "withdrawn" and row[1] == "none":
                tx.receipt = withdrawal
            return row[0] if row is not None else None

    async def withdraw_unsent_schedule_input(
        self, session_id: str, request_id: str, *, reason: str, before_first_attempt: bool,
        withdrawal: CommitReceipt | None = None,
    ) -> bool:
        """Close the original input before a native send reservation can win."""
        async with self.transaction(write=True) as tx:
            now = datetime.now(UTC).isoformat()
            cursor = await tx.execute(
                "UPDATE client_submissions SET execution_state='withdrawn',execution_owner=request_id,"
                "reason_code=?,withdrawn_at=?,updated_at=?,state_version=state_version+1 "
                "WHERE session_id=? AND request_id=? AND json_extract(payload,'$.source')='schedule' "
                "AND execution_state IN ('pending','running') AND delivery_state='none' "
                "AND (execution_owner IS NULL OR execution_owner=request_id) "
                "AND (? OR json_array_length(native_inputs)>0) AND NOT EXISTS ("
                "SELECT 1 FROM json_each(native_inputs) WHERE json_extract(value,'$.state') IS NOT 'not_sent')",
                (reason, now, now, session_id, request_id, before_first_attempt),
            )
            if cursor.rowcount != 1:
                return False
            tx.receipt = withdrawal
            return True

    async def withdraw_unsent_handoff(self, session_id: str, request_id: str, reason: str, *,
                                      withdrawal: CommitReceipt | None = None) -> str | None:
        async with self.transaction(write=True) as tx:
            previous = await _withdraw_unsent_handoff(tx, session_id, request_id, reason)
            if previous is not None:
                tx.receipt = withdrawal
            return previous

    async def recover_client_submissions(self, *, previous_writers_retired: bool = False) -> frozenset[str]:
        """Classify inputs and identify earlier generations needed for recovery.

        This snapshot is not retirement evidence. The startup caller needs
        verified installation ownership before treating its writers as gone.
        """
        async with self.transaction(write=True) as tx:
            generations = await tx.fetch_all(
                "SELECT DISTINCT i.execution_generation FROM client_submissions i WHERE i.payload IS NOT NULL "
                "AND i.execution_generation IS NOT NULL AND (? OR i.execution_state IN ('running','unknown') OR ("
                "i.client_id GLOB 'schedule:schedule:*' AND i.execution_owner=i.request_id "
                "AND json_extract(i.payload,'$.source')='schedule' AND json_extract(i.receipt,'$.accepted')=1 "
                "AND i.client_id='schedule:' || json_extract(i.payload,'$.delivery_id')))",
                (previous_writers_retired,),
            )
            # A confirmed original opening can outlive a lost product terminal.
            # This proof consumes its composer binding, independently of the
            # durable business outcome and the original writer's retirement.
            await consume_confirmed_conversation_openings(tx)
            for session_id, request_id in await tx.fetch_all(
                "SELECT session_id, request_id FROM client_submissions WHERE execution_state='running' "
                "AND json_extract(payload,'$.source')='handoff'",
            ):
                await _withdraw_unsent_handoff(tx, session_id, request_id, "service_restart_before_start")
            # Handoffs retire the history boundary together with the input.
            # Other historical rows still need explicit native evidence.
            await tx.execute(
                "UPDATE client_submissions SET execution_state='withdrawn',reason_code='service_restart_before_start',"
                "state_version=state_version+1,updated_at=? WHERE execution_state='running' AND delivery_state='none' "
                "AND json_extract(payload,'$.source') IS NOT 'handoff' "
                "AND json_array_length(native_inputs)>0 AND NOT EXISTS ("
                "SELECT 1 FROM json_each(native_inputs) WHERE json_extract(value,'$.state') NOT IN ('not_sent','rejected'))",
                (datetime.now(UTC).isoformat(),),
            )
            # Classify each newly interrupted writer once, before changing it
            # to unknown. Old unknown rows cannot invalidate a newer sample on
            # every subsequent restart. Ordinary messages may auto-compact too.
            from ..context_models import ContextState, invalidate_context

            for session_id, raw in await tx.fetch_all(
                "SELECT id,context_state FROM sessions WHERE context_state IS NOT NULL AND EXISTS ("
                "SELECT 1 FROM client_submissions i WHERE i.session_id=sessions.id AND i.execution_state='running')",
            ):
                state = ContextState.model_validate_json(raw)
                stale = invalidate_context(state, state.binding_target, "operation_unconfirmed")
                await tx.execute("UPDATE sessions SET context_state=? WHERE id=?", (stale.model_dump_json(), session_id))
            await tx.execute(
                "UPDATE client_submissions SET payload=json_set(payload,'$.ticket_instruction_intent.state','discarded',"
                "'$.ticket_instruction_intent.reason','service_restart_execution_unknown') "
                "WHERE json_extract(payload,'$.ticket_instruction_intent.state')='pending_confirmation'",
            )
            await tx.execute(
                "UPDATE client_submissions SET reason_code=CASE WHEN delivery_state='unknown' THEN reason_code "
                "WHEN execution_state='pending' "
                "THEN 'service_restart_before_start' ELSE 'service_restart_execution_unknown' END, "
                "execution_state=CASE WHEN execution_state='pending' THEN 'withdrawn' ELSE 'unknown' END, "
                "payload=CASE WHEN json_extract(payload,'$.handoff_intent.state') IN ('pending_validation','validated') "
                "THEN json_set(payload,'$.handoff_intent.state','withdrawn','$.handoff_intent.reason','service_restart_before_start') "
                "ELSE payload END,state_version=state_version+1,updated_at=? WHERE execution_state IN ('pending','running')",
                (datetime.now(UTC).isoformat(),),
            )
            return frozenset(row[0] for row in generations)

    async def list_recoverable_submissions(self, session_id: str, *, before: int | None = None,
                                            limit: int = 20) -> tuple[list[dict[str, Any]], int | None]:
        from .sessions import acp_quiet_deliveries

        async with self.transaction(write=False) as tx:
            quiet = await acp_quiet_deliveries(tx, session_id)
            query = (
                _SELECT.replace("SELECT ", "SELECT i.rowid,", 1) +
                "WHERE i.session_id=? AND i.payload IS NOT NULL AND i.dismissed=0 AND i.rowid<=? "
                # Skip ordinary settled inputs before probing their terminals. A steer
                # can still need a notice independently of its owner's result.
                f"AND ({_WITHDRAWN_OR_UNKNOWN} OR {_STEERED}) "
                f"AND (({_WITHDRAWN_OR_UNKNOWN} "
                "AND (i.delivery_state='unknown' OR m.id IS NULL OR i.delivery_state='none' "
                "AND (json_array_length(i.native_inputs)>0 OR json_extract(i.payload,'$.handoff_source') IS NOT NULL))) "
                f"OR {_NATIVE_STEER_NOTICE}) "
                "AND successor.client_id IS NULL ORDER BY i.rowid DESC LIMIT ?"
            )
            items: list[dict[str, Any]] = []
            last: int | None = None
            # Bound each read even when a quiet group spans several pages.
            # An unfinished cursor would be drained by Transaction.finish().
            upper = before - 1 if before is not None else 2**63 - 1
            batch_size = limit + 1
            while batch := await tx.fetch_all(query, (session_id, upper, batch_size)):
                for raw in batch:
                    item = _submission(raw[1:])
                    if _only_quiet_delivery(item, quiet):
                        continue
                    if len(items) == limit:
                        return items, last
                    items.append(item)
                    last = raw[0]
                if len(batch) < batch_size:
                    break
                upper = batch[-1][0] - 1
                batch_size = max(batch_size, 32)
            return items, None

    async def dismiss_client_submission(self, session_id: str, client_id: str) -> bool:
        async with self.transaction(write=True) as tx:
            cursor = await tx.execute(
                "UPDATE client_submissions AS i SET dismissed=1,state_version=state_version+1,updated_at=? "
                f"WHERE session_id=? AND client_id=? AND ({_WITHDRAWN_OR_UNKNOWN} OR {_NATIVE_STEER_NOTICE})",
                (datetime.now(UTC).isoformat(), session_id, client_id),
            )
            return cursor.rowcount == 1
