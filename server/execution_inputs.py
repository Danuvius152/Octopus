"""Recover human input and handoff evidence from a retained execution snapshot."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .knowledge import (
    AdmittedRequest,
    KnowledgeContext,
    RequestRef,
    decode_context,
    revise,
)
from .session_operations import TicketExecutionBinding, adopted_ticket_batch
from .submission_models import bound_execution_input


def saved_context(session_id: str, row: dict[str, Any]) -> KnowledgeContext | None:
    """Read the committed execution contract without reinterpreting raw controls."""
    payload = row["payload"]
    context = decode_context(payload.get("knowledge")) if payload else None
    if (context is None or context.trusted_request != payload.get("trusted_request")
            or context.mode == "read" and context.maintenance.may_submit):
        return None
    # Owned background work retains its original caller's origin; a direct
    # human input owns its own recorded context, including a batch amendment.
    if payload.get("source") == "human" and (
            context.origin.session_id != session_id or context.origin.request_id != row["request_id"]):
        return None
    return context


@dataclass(frozen=True)
class ExecutionHumanInputs:
    original: KnowledgeContext
    effective: KnowledgeContext
    primary: tuple[int, AdmittedRequest] | None
    steers: list[tuple[int, AdmittedRequest]]
    adopted_for: str | None
    progress_only: bool


def _bound_human_input(session_id: str, user_id: str | None, row: dict[str, Any],
                       *, steered: bool, proposal: TicketExecutionBinding | None) -> tuple[int, AdmittedRequest] | None:
    """Bind a human submission to the matching user message in its execution."""
    payload, receipt = row["payload"], row["receipt"]
    if (not isinstance(payload, dict) or payload.get("source") != "human"
            or not isinstance(receipt, dict) or receipt.get("accepted") is not True
            or receipt.get("disposition") != ("steered" if steered else "accepted")):
        return None
    pending = proposal is not None and pending_proposal_input(row, proposal, "steer" if steered else "start")
    if not pending and row["delivery_state"] not in ({"confirmed"} if steered else {"none", "confirmed"}):
        return None
    entries = row["native_inputs"]
    if entries and not pending:
        kind = "steer" if steered else "start"
        if row["delivery_state"] != "confirmed" or any(item["state"] == "unknown" for item in entries) or not any(
                item["state"] == "accepted" and item["kind"] == kind and item["input_id"] == row["request_id"] for item in entries):
            return None
    context = saved_context(session_id, row)
    metadata = row["tool_input"]
    request = metadata.get("request_context") if isinstance(metadata, dict) else None
    if (context is None or context.origin.user_id != user_id or not isinstance(request, dict)
            or request.get("request_id") != row["request_id"] or request.get("source") != "human"
            or request.get("work_id") != payload.get("work_id") or payload["operation"]["kind"] != "message"
            or row["content"] != payload["operation"]["content"] or not isinstance(row["seq"], int)
            or context.trusted_request != row["content"]):
        return None
    if not steered and decode_context(json.dumps(request.get("knowledge"))) != context:
        return None
    return row["seq"], AdmittedRequest(RequestRef(session_id, row["request_id"], user_id), context, payload.get("work_id"))


def pending_proposal_input(row: dict[str, Any], binding: TicketExecutionBinding, kind: str) -> bool:
    return row["delivery_state"] == "unknown" and bound_execution_input(row, binding, kind, "unknown") is not None


def confirmed_execution_from_inputs(session_id: str, snapshot: dict[str, Any], *,
                                    require_terminal: bool) -> ExecutionHumanInputs | None:
    return _execution_human_inputs(session_id, snapshot, require_terminal=require_terminal, proposal=None)


def ticket_proposal_inputs(session_id: str, snapshot: dict[str, Any],
                           binding: TicketExecutionBinding) -> ExecutionHumanInputs | None:
    """Read exact live inputs for a proposal that still needs terminal validation."""
    return _execution_human_inputs(session_id, snapshot, require_terminal=False, proposal=binding)


def _execution_human_inputs(session_id: str, snapshot: dict[str, Any], *, require_terminal: bool,
                            proposal: TicketExecutionBinding | None) -> ExecutionHumanInputs | None:
    try:
        original, owner = snapshot["original"], snapshot["owner"]
        if not isinstance(original["payload"], dict):
            return None
        context = saved_context(session_id, original)
        if (context is None or context.origin.user_id != owner or (require_terminal and original["terminal"] is None)
                or original["delivery_state"] == "unknown" and (
                    proposal is None or not pending_proposal_input(original, proposal, "start"))
                or original["execution_owner"] != original["request_id"]):
            return None
        base = context
        primary_row = snapshot["primary"]
        primary = (_bound_human_input(session_id, owner, primary_row, steered=False, proposal=proposal)
                   if primary_row is not None else None)
        seen = set()
        steers: list[tuple[int, AdmittedRequest]] = []
        for inline in snapshot["inputs"]:
            payload, receipt = inline["payload"], inline["receipt"]
            if (not isinstance(payload, dict)
                    or not isinstance(receipt, dict) or receipt.get("accepted") is not True
                    or receipt.get("disposition") != "steered"):
                return None
            if payload.get("return_attempt_id") is not None:
                # The decoded managed member belongs to the carrier's input
                # history. It contributes no human instruction or authority.
                continue
            if payload.get("source") != "human":
                return None
            delivery = inline["delivery_state"]
            if delivery == "none":
                continue  # The durable unknown marker precedes any frame send.
            if inline["request_id"] in seen:
                return None
            seen.add(inline["request_id"])
            member = _bound_human_input(session_id, owner, inline, steered=True, proposal=proposal)
            if member is None:
                return None
            _, admitted = member
            merged = decode_context(json.dumps(inline["tool_input"]["request_context"].get("knowledge")))
            expected = revise(context, admitted, {"prompt": admitted.context.trusted_request}, human=True)
            if merged is None or merged != expected:
                return None
            context = merged
            steers.append(member)
        return ExecutionHumanInputs(base, context, primary, steers, adopted_ticket_batch(original["payload"]),
                                    original["payload"].get("ticket_batch_progress_only", False))
    except (KeyError, TypeError, ValueError):
        return None


def confirmed_handoff_opening(row: dict[str, Any]) -> bool:
    """Automatic returns need a completed, natively accepted opening."""
    payload = row["payload"]
    return (payload.get("source") == "handoff" and bool(payload.get("fresh_native_id"))
            and row["delivery_state"] == "confirmed" and (row["terminal"] or {}).get("status") == "success")
