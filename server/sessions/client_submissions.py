"""Browser input recovery, independent of the process-local dispatch queue."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from functools import partial
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError

from ..attachments import AttachmentUnavailable, validate_message_attachments
from ..conversation_handoff import HANDOFF_REFUSALS
from ..diagnostics import diagnostic_content
from ..execution_inputs import (
    ExecutionHumanInputs,
    confirmed_execution_from_inputs,
    saved_context,
)
from ..monitor.files import check_public_file
from ..service_health import ServiceUnavailable
from ..session_operations import (
    HANDOFF_ADMISSION_CLOSED,
    ConversationHandoffSource,
    permits_input_recovery,
)
from ..submission_models import (
    ClientSubmissionStatus,
    CompactInProgress,
    InputAdmissionNotReady,
    decode_native_input,
)
from .runtime_types import PreviousWriterUnconfirmed, QuotaExceeded

if TYPE_CHECKING:
    from ..database import Database
    from ..db.transaction import Transaction
    from ..knowledge import KnowledgeContext
    from ..submission_models import ClientSubmissionRequest
    from . import SessionManager
    from .base import PendingInput, SessionManagerBase, SessionRequest
    from .submission import SubmissionReceipt

logger = logging.getLogger(__name__)


def input_digest(payload: dict[str, Any]) -> str:
    """Identity covers the submitted content; attachment bytes are saved too."""
    if payload.get("kind") == "compact":
        return hashlib.sha256(b'{"kind":"compact"}').hexdigest()
    value = {key: payload[key] for key in ("content", "attachment_ids", "wiki_mode")}
    if payload.get("recovery_of_client_id"):
        value["recovery_of_client_id"] = payload["recovery_of_client_id"]
    if payload.get("handoff_source"):
        value["handoff_source"] = payload["handoff_source"]
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def execution_context(database: Database, session_id: str, original_row: dict[str, Any]) -> KnowledgeContext | None:
    execution = await confirmed_execution(database, session_id, original_row["request_id"])
    return execution.effective if execution else None


async def confirmed_execution(database: Database, session_id: str, request_id: str,
                              *, require_terminal: bool = True,
                              transaction: Transaction | None = None) -> ExecutionHumanInputs | None:
    """Recover an execution's confirmed human inputs and effective contract.

    Continuations require the original terminal. Handoff registration can inspect
    the live carrier to resolve message identity. Both read the same persisted
    delivery acknowledgments and verify the execution owner and message order.
    """
    try:
        snapshot = await database.execution_context_inputs(session_id, request_id, transaction=transaction)
    except (KeyError, TypeError, ValueError):
        return None
    return (confirmed_execution_from_inputs(session_id, snapshot, require_terminal=require_terminal)
            if snapshot is not None else None)


def _files(session_id: str, identifiers: list[str], *, user_id: str) -> list[dict[str, Any]]:
    result = []
    for record in validate_message_attachments(session_id, identifiers, user_id=user_id):
        try:
            with record.path.open("rb") as stream:
                check_public_file(record.path, stream.fileno())
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
        except OSError as error:
            raise AttachmentUnavailable() from error
        result.append({"id": record.id, "filename": record.filename, "size": record.size,
                       "mime_type": record.mime_type, "sha256": digest})
    return result


async def load_pending_input(manager: SessionManager, session_id: str, pending: PendingInput) -> SessionRequest:
    from .base import CompactRequest, QueuedPrompt

    row = await manager.input_database().get_submission_for_request(session_id, pending.request_id)
    # Stop can retain an unstarted original claim in this process's queue.
    # It is reloadable only under that same generation and before any frame
    # delivery; restart/unknown inputs never re-enter this queue.
    retained_claim = row is not None and row["execution_state"] == "running" and (
        row["execution_generation"] == manager._dispatch_generation and row["delivery_state"] == "none"
    )
    if row is None or not (row["execution_state"] == "pending" or retained_claim) or row["payload"] is None:
        raise ValueError("The queued input is no longer pending")
    payload = row["payload"]
    operation = payload["operation"]
    if operation["kind"] == "compact":
        return CompactRequest(request_id=row["request_id"], priority=pending.priority, order=payload["order"],
                              native_session_id=payload["native_session_id"])
    context = saved_context(session_id, row)
    session = manager.get_session(session_id)
    if context is None or session is None or context.origin.user_id != session.user_id:
        raise ValueError("The saved input has no valid request context")
    return QueuedPrompt(
        operation["content"], operation["attachment_ids"], wiki_mode=context.mode,
        trusted_request=payload["trusted_request"], knowledge_context=context,
        source=payload["source"], priority=pending.priority, request_id=row["request_id"],
        delivery_id=payload["delivery_id"], work_id=payload["work_id"], order=payload["order"],
        question_session_id=payload["question_session_id"], question_id=payload["question_id"],
        batch_return=payload.get("batch_return", False),
        return_handoff_parent=payload.get("return_handoff_parent"),
        ticket_batch_candidate_for=payload.get("ticket_batch_candidate_for"),
        return_attempt_id=payload.get("return_attempt_id"),
        handoff_source=(ConversationHandoffSource.model_validate(payload["handoff_source"])
                        if "handoff_source" in payload else None),
        handoff_client_id=row["client_id"] if "handoff_source" in payload else None,
        git_anchor=pending.git_anchor,
        build_directory=pending.build_directory,
    )


def status_from_row(session_id: str, row: dict[str, Any], *, include_input=True) -> dict[str, Any]:
    context = saved_context(session_id, row)
    state = row["execution_state"]
    owner = row["execution_owner"] or row["request_id"]
    terminal = row["terminal"]
    managed_inline = owner != row["request_id"] and bool((row["payload"] or {}).get("return_attempt_id"))
    if row["delivery_state"] == "unknown" and (managed_inline or any(
        decode_native_input(evidence).inline_owner == owner for evidence in row["native_inputs"]
    )):
        terminal = None
    withdrawn_opening = state == "withdrawn" and bool((row["payload"] or {}).get("handoff_source"))
    unsent = row["delivery_state"] == "none" and (row["native_inputs"] or withdrawn_opening)
    if terminal is not None and row["delivery_state"] != "unknown" and not unsent:
        state = "done"
    receipt = row["receipt"]
    if (state == "pending" and receipt and receipt.get("disposition") == "steered"
            and row["reason_code"] in {"steer_requeued", "steer_pending_limit", "steer_retention_limit"}):
        # Report dispatch separately from the original build or batch ownership.
        receipt = {**receipt, "disposition": "accepted"}
    result = {"session_id": session_id, "client_request_id": row["client_id"], "request_id": row["request_id"],
              "operation": row["payload"]["operation"]["kind"] if row["payload"] else "message",
              **(receipt or {"accepted": state in {"pending", "running", "done"}})}
    result["execution"] = {"state": state, "reason_code": row["reason_code"],
                           "state_version": row["state_version"], "updated_at": row["updated_at"],
                           "execution_owner_request_id": owner,
                           "delivery_state": row["delivery_state"],
                           "native_inputs": row["native_inputs"],
                           "recoverable_input": context is not None and state == "withdrawn"
                           and permits_input_recovery(row["payload"])
                           and not row["dismissed"] and not row["recovered_by"]}
    if terminal is not None:
        result["outcome"] = diagnostic_content(terminal)
    if row["recovery_of"]:
        result["recovery_of_client_id"] = row["recovery_of"]
    if row["recovered_by"]:
        result["recovered_by_client_id"] = row["recovered_by"]
    if state == "unknown" and row.get("quiet_delivery"):
        result["state"] = "unknown"
    elif state == "unknown":
        result.update(state="unknown", code="execution_unknown" if row["payload"] else "admission_unknown",
                      message={
                          "service_restart_execution_unknown": "The service restarted after execution may have begun. Review the input and conversation; it will not run again automatically.",
                          "steer_delivery_unknown": "Delivery to the active model was not acknowledged. Its result does not confirm whether this input was received; review it before starting new work.",
                          "input_acceptance_unknown": "The native runtime may have received this input, but acceptance is unconfirmed. Review the saved input and results; it will not be replayed automatically.",
                      }.get(row["reason_code"], "Execution is unconfirmed. Review the saved input and conversation; this request will not run again automatically."))
    elif receipt is None and terminal is None and state not in {"withdrawn", "rejected"}:
        result.update(accepted=False, state="unknown", code="admission_unknown",
                      message="Admission is not yet confirmed. Confirm this same submission identity before sending new work.")
    elif state == "withdrawn" and row["reason_code"] != HANDOFF_ADMISSION_CLOSED:
        refusal = HANDOFF_REFUSALS.get(row["reason_code"])
        result["message"] = (str(refusal()) if refusal is not None else
                             "This compaction was withdrawn before execution. It will not run again automatically."
                             if result["operation"] == "compact" else
                             "This saved build is read-only. Use Iterate in the application to request a new change."
                             if (row["payload"] or {}).get("source") == "application" else
                             "This retained input has no verifiable request context. Review the original record; it cannot be recovered."
                             if context is None else
                             "This input was withdrawn before execution. You can restore it and send it again."
                             if result["execution"]["recoverable_input"] else
                             "This input was withdrawn before execution. The saved record is read-only.")
    if any(item.get("kind") == "steer" and item["state"] == "accepted" for item in row["native_inputs"]):
        result["message"] = "The native runtime accepted this input. Model processing is unconfirmed; the root result does not prove this instruction was consumed."
    if row["payload"] and row["payload"].get("source") == "handoff":
        from .handoff import handoff_receipt

        handoff = handoff_receipt(row, row["payload"]["delivery_id"])
        result["message"] = f"Ticket handoff {handoff['handoff_id']}: {handoff['state']}. Check this original handoff ID to resume."
        if handoff.get("native_delivery_state") == "unknown":
            result["message"] = f"Ticket handoff {handoff['handoff_id']} started. Native input delivery is unconfirmed."
    if include_input and row["payload"] is not None:
        payload = row["payload"]
        result["input"] = (payload["operation"] if payload["operation"]["kind"] == "compact" else
            {**payload["operation"], "attachments": payload.get("attachments", []), "wiki_mode": context.mode if context else None})
    return result


async def submission_status(manager: SessionManager, session_id: str, client_id: str) -> dict[str, Any] | None:
    row = await manager.input_database().get_client_submission(session_id, client_id, for_display=True)
    return status_from_row(session_id, row) if row is not None else None


async def submit_client_operation(manager: SessionManager, session_id: str,
                                  request: ClientSubmissionRequest) -> dict[str, Any]:
    operation = request.session_operation()
    # An old browser can still ask for its original receipt. An empty
    # precondition rejects only a new admission inside the Owner.
    expected_backend = request.expected_backend.value if request.expected_backend else ""
    if operation.kind == "compact":
        return await submit_client_compact(manager, session_id, request.client_request_id, expected_backend=expected_backend)
    return await submit_client_message(
        manager, session_id, operation.content, operation.attachment_ids, request.client_request_id,
        wiki_mode=operation.wiki_mode,
        recovery_of_client_id=request.recovery_of_client_id,
        expected_backend=expected_backend,
        handoff_source=request.handoff_source,
    )


async def _submit_client_input(manager: SessionManager, session_id: str, client_id: str, digest: str,
                               admit: Callable[[], Awaitable[SubmissionReceipt]], *, closed_message: str,
                               legacy_digest: str | None = None) -> dict[str, Any]:
    base = {"session_id": session_id, "client_request_id": client_id}
    try:
        database = manager.input_database()
    except InputAdmissionNotReady as error:
        return {**base, "accepted": False, "code": error.code, "message": str(error)}

    try:
        row = await database.get_client_submission(session_id, client_id, for_display=True)
        if row is None:
            try:
                receipt = await admit()
            except (QuotaExceeded, ValueError) as error:
                # The Owner can encounter an original receipt that committed
                # after our first read. Establish its state before refusing.
                database.health.require_healthy()
                row = await database.get_client_submission(session_id, client_id, for_display=True)
                if row is None:
                    refusal = {**base, "accepted": False, "code": getattr(error, "code", "admission_refused"),
                               "message": str(error)}
                    if isinstance(error, CompactInProgress):
                        refusal.update(canonical_request_id=error.request_id, canonical_client_request_id=error.client_id)
                    return refusal
            else:
                if not receipt.accepted:
                    return {**base, "accepted": False, "disposition": receipt.disposition, "message": closed_message}
                row = await database.get_client_submission(session_id, client_id, for_display=True)
                assert row is not None
        closed = row["payload"] is None and row["reason_code"] == HANDOFF_ADMISSION_CLOSED
        if (not closed and row["payload_sha256"] != digest
                and (legacy_digest is None or row["payload_sha256"] != legacy_digest)):
            return {**base, "accepted": False, "code": "submission_conflict",
                    "message": "This submission identity already belongs to different input."}
        status = ClientSubmissionStatus.model_validate(status_from_row(session_id, row))
        return status.model_dump(mode="json", exclude_unset=True)
    except ServiceUnavailable:
        raise
    except Exception as error:
        # An ending Owner may wrap the original failure when waking its waiter.
        # Check the captured database's health in memory before classifying it.
        database.health.require_healthy()
        logger.error("Client submission admission is unconfirmed session=%s client=%s error=%s",
                     session_id, client_id, type(error).__name__, exc_info=not isinstance(error, ValidationError))
        return {**base, "accepted": False, "state": "unknown", "code": "admission_unknown",
                "message": "Input saving is unconfirmed. Keep your draft and confirm this submission before sending new work."}


async def submit_client_compact(
    manager: SessionManager, session_id: str, client_id: str, *, expected_backend: str | None = None,
) -> dict[str, Any]:
    return await _submit_client_input(
        manager, session_id, client_id, input_digest({"kind": "compact"}),
        partial(manager.start_compact, session_id, client_request_id=client_id, expected_backend=expected_backend),
        closed_message="This conversation is closed to new operations.",
    )


def _prior_wiki_mode(content: str, selected: str | None) -> str | None:
    """Reproduce only the pre-first-line receipt identity, never an authorization."""
    if selected in {"read", "maintain"}:
        return selected
    words = content.split(maxsplit=2)
    if words[:1] == ["/wiki维护"]:
        return "maintain"
    if words[:1] == ["/wiki"]:
        return "maintain" if len(words) > 1 and words[1] in {"maintain", "维护"} else "auto"
    return None


async def submit_client_message(manager: SessionManager, session_id: str, content: str, attachment_ids: list[str],
                                client_id: str, *, wiki_mode: str | None,
                                expected_backend: str | None = None, recovery_of_client_id: str | None = None,
                                handoff_source: ConversationHandoffSource | None = None) -> dict[str, Any]:
    from ..wiki.tasks import SplitWikiCommand, explicit_mode

    try:
        mode = explicit_mode(content, wiki_mode)
    except SplitWikiCommand:
        # Defer refusal to knowledge admission after checking for a saved receipt.
        mode = _prior_wiki_mode(content, wiki_mode)
    payload: dict[str, Any] = {"content": content, "attachment_ids": attachment_ids, "wiki_mode": mode}
    if recovery_of_client_id:
        payload["recovery_of_client_id"] = recovery_of_client_id
    if handoff_source:
        payload["handoff_source"] = handoff_source.model_dump()
    # BOM trimming can also change the classification of a valid command.
    # Only the prior digest may vary; the raw text, attachments and controls stay fixed.
    prior = _prior_wiki_mode(content, wiki_mode) if "\ufeff" in content else mode
    legacy_digest = input_digest(payload | {"wiki_mode": prior}) if prior != mode else None
    return await _submit_client_input(
        manager, session_id, client_id, input_digest(payload),
        partial(manager.start_message, session_id, content, attachment_ids=attachment_ids, steerable=True,
            client_request_id=client_id, recovery_of_client_id=recovery_of_client_id,
            wiki_mode=mode, expected_backend=expected_backend, handoff_source=handoff_source),
        legacy_digest=legacy_digest,
        closed_message="This conversation is closed to new messages. Your message was not accepted.",
    )


async def claim_input(manager: SessionManager, session_id: str, request_id: str, *, owner: str | None = None) -> bool:
    return await manager.input_database().claim_client_submission(
        session_id, request_id, owner or request_id, manager._dispatch_generation)


async def validate_claimed_attachments(manager: SessionManager, session_id: str, request_id: str) -> None:
    stored = await manager.input_database().get_submission_for_request(session_id, request_id)
    if stored is not None:
        payload = stored["payload"]
        if payload is not None and payload["operation"]["kind"] == "message":
            session = manager.get_session(session_id)
            if session is None or session.user_id is None:
                raise AttachmentUnavailable()
            observed = await asyncio.to_thread(_files, session_id, payload["operation"]["attachment_ids"], user_id=session.user_id)
            if observed != payload.get("attachments", []):
                raise AttachmentUnavailable("Required attachments changed after this input was accepted. Restore the input and re-upload the complete files.")


async def require_retired_writers(manager: SessionManagerBase, session_id: str) -> None:
    from ..app_writers import EXIT_MESSAGE, input_key
    from ..execution_identity import process_group_exited
    db = manager.input_database()
    if await db.blocked_writer(session_id):
        raise PreviousWriterUnconfirmed(EXIT_MESSAGE)
    for row in await db.uncertain_submission_writers(session_id):
        if input_key(session_id, row["request_id"], row["execution_generation"], row["execution_boot"],
                     row["process_group"]) in db.retired_app_inputs:
            continue
        if row["execution_generation"] in manager._retired_dispatch_generations:
            continue
        if row["delivery_state"] != "unknown" and row["terminal"] is not None:
            continue
        # A failed Owner outlives the archived Session. Its successful cleanup
        # proves retirement only for its own captured inputs in this run.
        if row["execution_generation"] == manager._dispatch_generation and any(
            owner.session.id == session_id and owner.session.origin == "application" and owner.session.app_id is not None
            and owner.session is not manager.sessions.get(session_id)
            and row["request_id"] in owner.ended_input_ids
            and row["execution_owner"] in owner.ended_input_ids
            and owner.resource_cleanup is not None and owner.resource_cleanup.done()
            and not owner.resource_cleanup.cancelled() and owner.resource_cleanup.exception() is None
            for owner in manager._session_owners.values()
        ):
            continue
        if not process_group_exited(row["process_group"], row["execution_boot"]):
            raise PreviousWriterUnconfirmed(
                "Previous execution has an unknown result and its process exit is unconfirmed. "
                "Hiding its saved input does not retire the writer. Wait for the original execution "
                "to stop, or restart through the managed service. Standalone execution requires "
                "independent confirmation that the previous writer has exited."
            )
