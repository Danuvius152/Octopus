"""Sessions, their messages, and the fork graph.

One slice of the persistence layer. These were methods on a single 2,600-line
`Database` class; splitting them by domain (§3 A4) keeps each file about one
subject, while `Database` still presents them as one object so no call site
changed.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import aiosqlite
from pydantic import ValidationError

from ..application_resources import BuildRefused
from ..diagnostics import history_diagnostics
from ..message_relations import (
    ForkMessageClaim,
    install_new_session_relations,
    require_message_relations,
    snapshot_fork_relations,
)
from ..models import (
    BackendKind,
    FinalAnswerRef,
    MessageContent,
    MessageExportPage,
    MessageExportSnapshot,
    NativeDetailPage,
    TurnOutcome,
)
from ..runtime_record_reads import (
    ACP_GROUP_SUBMISSIONS_SQL,
    FACT_COLUMNS,
    AcpExitOpeningMissing,
    AcpGroupEvidence,
    AcpGroupScope,
    RuntimeFact,
    RuntimeHistory,
    RuntimeRecordError,
    RuntimeRecordReadBudgetExceeded,
    SavedToolContext,
    VersionedTerminal,
    acp_group_failure,
    acp_group_input_issue,
    acp_group_message_evidence_query,
    acp_group_source,
    acp_history_group_claims,
    acp_invocation_tools_query,
    acp_resume_audit_query,
    acp_resume_exits_query,
    acp_resume_inputs_query,
    acp_steer_link,
    answer_bodies_query,
    answer_fragments,
    blocks_acp_steer_result,
    claims_acp_group_record,
    claims_acp_input_group,
    claims_acp_resume_exit,
    command_launch_facts_query,
    decode_acp_group_user_input,
    decode_acp_history_observation,
    decode_copied_result_input,
    decode_message_runtime_fields,
    decode_terminal_input,
    has_native_response_evidence,
    history_message,
    inspect_runtime_fact,
    inspect_runtime_relation,
    inspect_runtime_terminal,
    is_versioned_runtime_fields,
    previous_acp_delegation_query,
    proved_acp_invocation_cards,
    read_acp_input_group,
    read_saved_terminal,
    related_facts_query,
    runtime_fact_row,
    saved_terminal_outcome,
    supports_acp_history,
    unbound_invocation_scope,
    validate_acp_exit_group,
    validate_acp_history_observation,
    validate_acp_input_group_members,
    validate_acp_input_group_opening,
    validate_acp_resume_exit_terminal,
    validate_native_response_terminal,
    validate_runtime_transcript,
)
from ..runtime_records import (
    AcpInputGroup,
    AcpRecordSource,
    AcpResumeExit,
    VersionedFinalAnswerRef,
    has_versioned_record,
)
from ..session_operations import (
    HANDOFF_ADMISSION_CLOSED,
    ConversationHandoffSource,
    ResumeAssessment,
    validate_compact_effect,
)
from ..session_results import (
    SessionResult,
    committed_versioned_result,
    legacy_terminal_result,
    project_legacy_result,
    validate_imported_legacy_answers,
)
from ..submission_models import (
    NATIVE_INPUT_BACKENDS,
    AcpHistoryInstallation,
    AcpHistoryMember,
    AcpHistoryObservation,
    AcpNativeInputEvidence,
    ResumeAuditScope,
    ResumeInputProof,
    SavedResumeInput,
    decode_native_input,
    read_acp_history_installation,
    require_acp_history_group,
)
from .agents import require_agent_not_deleting
from .applications import (
    _INPUT_TERMINAL,
    _MESSAGE_INPUT,
    ApplicationDeleting,
    _attach_latest_builds,
    _has_active_build_input,
    _latest_independent_build_request,
    application_deletion_blocks_session,
    require_application_writable,
    retain_application_session_owner,
    retain_delegated_roles,
    writer_application,
    writer_role,
)
from .base import ConfigurationGuard, DatabaseBase
from .bg_tasks import read_resume_bg_starts
from .client_submissions import (
    _BATCH_NOT_REPLACED,
    ACP_INLINE_STEER,
    ACP_INLINE_TERMINAL_STATE,
    INDEPENDENT_HUMAN_INPUT,
    ClientSubmissionsMixin,
    TicketInstructionConflict,
    _withdraw_unsent_handoff,
    consume_confirmed_conversation_openings,
    ticket_review_stage,
)
from .delegation_evidence import (
    DelegationAdmission,
    check_delegation_deletion,
    preserve_deleted_delegation_admissions,
    preserve_superseded_delegation_conflicts,
    read_delegation_admissions,
)
from .forks import (
    REVERT_MATCH,
    RestoreTarget,
    RevertAdmission,
    RevertState,
    RewindBinding,
    published_session,
)
from .schedules import ScheduleFireDeletionPending
from .transaction import OptionalReadBudgetExceeded, Transaction
from .users import owner_is_available

if TYPE_CHECKING:
    from ..knowledge import AdmittedRequest


class TicketReviewAdmissionClosed(ValueError):
    """The formal review's ticket has changed or no longer accepts reviews."""


class TicketHandoffActivationClosed(ValueError):
    """The validated proposal lost its authorization before the native detach."""


class MessageExportError(ValueError):
    """A scoped export cannot provide a usable fixed-member page."""


class DuplicateMessageSequences(ValueError):
    """A fork snapshot cannot map its relations to unique copied rows."""


class SessionImportContentError(ValueError):
    """A prepared transcript cannot be represented as stored JSON and numbers."""


@dataclass(frozen=True)
class SavedTerminal:
    outcome: dict[str, Any]
    created_at: str
    seq: int

    @classmethod
    def from_row(cls, row: Any) -> SavedTerminal | None:
        outcome = saved_terminal_outcome(row[:8], row[8])
        return cls(outcome, row[9], row[0]) if outcome is not None else None


class TerminalInsertRejected(aiosqlite.IntegrityError):
    """No prior terminal existed and SQLite rejected the provisional insert."""


class TerminalConflict(ValueError):
    """Keep the prior decision observed before any provisional writes."""

    def __init__(self, row: Any, request_id: str):
        super().__init__("terminal record conflict")
        self.existing: SavedTerminal | None = None
        if row is not None and row[1:3] == ("system", "result"):
            try:
                saved = SavedTerminal.from_row(row)
                if saved is not None and TurnOutcome.model_validate(saved.outcome).request_id == request_id:
                    self.existing = saved
            except (ValueError, TypeError, RecursionError):
                return


@dataclass(frozen=True)
class TerminalCommit:
    restored_history: str | None
    content: Any
    ticket_batch_id: str | None
    answer_promotions: tuple[int, ...] = ()
    schedule_withdrawn: bool = False
    conversation_opening_confirmed: bool = False


_HANDOFF_INPUT = ("role='user' AND type='text' AND CASE WHEN json_valid(tool_input) "
                  "THEN json_extract(tool_input,'$.request_context.source')='handoff' "
                  "AND json_extract(tool_input,'$.handoff_withdrawn') IS NOT 1 ELSE 0 END "
                  # A recorded prompt can still be withdrawn before business delivery.
                  "AND NOT EXISTS(SELECT 1 FROM client_submissions h WHERE h.session_id=messages.session_id "
                  "AND h.request_id=CASE WHEN json_valid(messages.tool_input) "
                  "THEN json_extract(messages.tool_input,'$.request_context.request_id') END "
                  "AND h.execution_state='running' AND h.delivery_state='none' "
                  "AND json_extract(h.payload,'$.fresh_native_id') IS NULL "
                  "AND json_extract(h.payload,'$.handoff_start') IS NULL)")

_MESSAGE_COLUMNS = (
    "seq, role, type, content, tool_name, tool_input, tool_use_id, "
    "is_error, session_id_ref, cost, attachments, git_head, "
    "git_status_clean, created_at, runtime_metadata, git_ignored_baseline, terminal_request_id"
)

_INSERT_MESSAGE = (
    "INSERT INTO messages "
    "(session_id, seq, role, type, content, tool_name, tool_input, "
    "tool_use_id, is_error, session_id_ref, cost, attachments, "
    "git_head, git_status_clean, created_at, runtime_metadata, terminal_request_id, git_ignored_baseline) "
    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
)


async def prepare_message_insert(tx: Transaction) -> None:
    """Compile the message INSERT and its triggers without adding a row."""
    await tx.execute_many(_INSERT_MESSAGE, ())


def _message_values(
    session_id: str,
    seq: int,
    role: str,
    type: str,
    content: Any = None,
    tool_name: str | None = None,
    tool_input: dict[str, Any] | None = None,
    tool_use_id: str | None = None,
    is_error: bool | None = None,
    session_id_ref: str | None = None,
    cost: float | None = None,
    attachments: list[dict[str, Any]] | None = None,
    git_head: str | None = None,
    git_status_clean: bool | None = None,
    created_at: str | None = None,
    runtime_metadata: dict[str, Any] | None = None,
    terminal_request_id: str | None = None,
    git_ignored_baseline: str | None = None,
    *,
    allow_nan: bool = True,
) -> tuple[Any, ...]:
    if not allow_nan and cost is not None and not math.isfinite(cost):
        raise ValueError("Message cost must be finite")
    return (
        session_id, seq, role, type,
        json.dumps(content, allow_nan=allow_nan) if content is not None else None,
        tool_name, json.dumps(tool_input, allow_nan=allow_nan) if tool_input is not None else None, tool_use_id,
        int(is_error) if is_error is not None else None,
        session_id_ref, cost, json.dumps(attachments, allow_nan=allow_nan) if attachments else None,
        git_head, int(git_status_clean) if git_status_clean is not None else None,
        created_at or datetime.now(UTC).isoformat(),
        json.dumps(runtime_metadata, allow_nan=allow_nan) if runtime_metadata is not None else None,
        terminal_request_id, git_ignored_baseline,
    )


def prepare_imported_message_rows(
    session_id: str, history: list[MessageContent], *, typed_backend: str | None = None,
) -> list[tuple[Any, ...]]:
    """Encode the transcript before taking the configuration or SQLite write lock."""
    from ..acp_form import SavedAcpFormBindings, has_versioned_form_record

    if typed_backend is not None:
        questions: dict[str, dict[str, Any]] = {}
        forms = SavedAcpFormBindings(typed_backend)
        last = -1
        terminals: set[str] = set()
        rows: dict[int, dict[str, Any]] = {}
        for message in history:
            seq, terminal = message.seq, message.terminal_request_id
            if type(seq) is not int or not last < seq < 9007199254740991:
                raise RuntimeRecordError("invalid_transcript_sequence")
            last = seq
            body = message.content
            if terminal is not None:
                if (terminal in terminals or not terminal or message.role.value != "system" or message.type != "result"
                        or not isinstance(body, dict) or body.get("request_id") != terminal):
                    raise RuntimeRecordError("invalid_transcript_terminal")
                terminals.add(terminal)
            question_id = message.tool_use_id
            original = questions.get(question_id) if question_id is not None else None
            forms.observe(message.type, question_id, message.tool_input or {}, request_id=terminal, original=original)
            if message.type == "question_request" and question_id is not None and message.tool_input is not None:
                questions[question_id] = message.tool_input
            rows[seq] = message.model_dump()
        validate_runtime_transcript(rows.values(), typed_backend)
        validate_imported_legacy_answers(rows, typed_backend)
    elif any(has_versioned_record(message.type, message.content, message.runtime_metadata.model_dump()
                                  if message.runtime_metadata is not None else None)
             or claims_acp_group_record(message.type, message.terminal_request_id, message.tool_input)
             or claims_acp_resume_exit(message.type, message.terminal_request_id, message.tool_input)
             or claims_acp_input_group(message.type, message.terminal_request_id, message.tool_input)
             or has_versioned_form_record(message.type, message.tool_input)
             or message.type == "result" and has_native_response_evidence(message.tool_input) for message in history):
        raise RuntimeRecordError("versioned_history_requires_typed_transcript")
    try:
        return [
            _message_values(
                session_id=session_id,
                seq=message.seq if typed_backend is not None and message.seq is not None else seq,
                role=message.role.value,
                type=message.type,
                content=message.model_dump(include={"content"})["content"] if message.type == "tool_patch" else message.content,
                tool_name=message.tool_name,
                tool_input=_typed_import_tool_input(message, typed_backend) if typed_backend is not None else message.tool_input,
                tool_use_id=message.tool_use_id,
                is_error=message.is_error,
                session_id_ref=message.session_id,
                cost=message.cost,
                attachments=[attachment.model_dump() for attachment in message.attachments],
                created_at=message.created_at,
                runtime_metadata=message.runtime_metadata.model_dump() if message.runtime_metadata else None,
                terminal_request_id=message.terminal_request_id if typed_backend is not None else None,
                allow_nan=False,
            )
            for seq, message in enumerate(history)
        ]
    except RuntimeRecordError:
        raise
    except ValueError as error:
        raise SessionImportContentError("Cannot encode imported message rows") from error


def _typed_import_tool_input(message: MessageContent, backend: str) -> dict[str, Any] | None:
    inputs, content = message.tool_input, message.content
    if message.terminal_request_id is None or not isinstance(content, dict):
        return inputs
    # Only this import can mark a scoped group terminal as coming from a
    # transcript without submission receipts. A later copy retains the mark.
    if inputs is not None:
        inputs = {key: value for key, value in inputs.items()
                  if key not in {"imported_acp_answer_group", "imported_acp_input_group"}}
    if claims_acp_input_group(message.type, message.terminal_request_id, inputs):
        inputs = {**(inputs or {}), "imported_acp_input_group": True}
    metadata = message.runtime_metadata.model_dump() if message.runtime_metadata is not None else None
    if backend == BackendKind.antigravity_cli and (
        has_versioned_record("result", content, metadata) or claims_acp_group_record("result", message.terminal_request_id, inputs)
    ):
        terminal = inspect_runtime_terminal(message.model_dump(), backend)
        if terminal.acp_opening_only is not None:
            return {**(inputs or {}), "imported_acp_input_group": True}
        if terminal.acp_answer_group is not None or acp_group_failure(terminal):
            return {**(inputs or {}), "imported_acp_answer_group": True}
    if content.get("operation") != "compact" and content.get("compact") is None:
        return inputs
    try:
        outcome = TurnOutcome.model_validate(content)
        context = (inputs or {}).get("attempt_context")
        if (content.get("kind") != "outcome" or outcome.operation != "compact" or outcome.final_answer is not None
                or "attempt_context" in (inputs or {}) and (
                    not isinstance(context, dict) or context.get("request_id") != message.terminal_request_id
                    or not isinstance(context.get("attempt_id"), str) or not context["attempt_id"])):
            raise ValueError("Compact history is inconsistent")
        validate_compact_effect(outcome.compact, outcome.status)
    except ValueError:
        raise RuntimeRecordError("invalid_transcript_compact") from None
    # The import owns this provenance tag. It creates no original submission
    # or copy evidence that could establish native acceptance.
    return {**(inputs or {}), "imported_compact": True}


_SESSION_COLUMNS = (
    "id name working_dir created_at claude_session_id credential_id archived agent_id origin backend "
    "parent_session_id delegation_request forked_from_session_id fork_after_seq fork_needs_replay fork_metadata "
    "fork_revert_record fork_status app_id model user_id reasoning_effort service_tier context_state defaults_source "
    "configuration_version rewind_device rewind_inode app_device app_inode app_role"
).split()

_SESSION_PROJECTION = ",".join(f"s.{column}" for column in _SESSION_COLUMNS) + (
    ", (SELECT CASE WHEN json_extract(i.payload,'$.ticket_batch') IN ('registered','finishing') THEN i.request_id END "
    f"FROM client_submissions i WHERE i.session_id=s.id AND {INDEPENDENT_HUMAN_INPUT} "
    "ORDER BY i.rowid DESC LIMIT 1)"
)
# An explicit close of an unused ID reserves the receipt, not an input.
# Legacy rows without an input payload still count toward conversation use.
_HAS_ADMITTED_INPUT = (
    "EXISTS(SELECT 1 FROM client_submissions WHERE session_id=s.id AND (payload IS NOT NULL OR reason_code IS NOT ?))"
)
_HAS_INPUTS = f"(EXISTS(SELECT 1 FROM messages WHERE session_id=s.id) OR {_HAS_ADMITTED_INPUT})"
_UNRETIRED_REVERT = "origin='fork' AND fork_status IN ('reverting','pending')"
HAS_REVERTING_FORK = f"SELECT 1 FROM sessions WHERE {_UNRETIRED_REVERT} AND id IN (SELECT value FROM json_each(?)) LIMIT 1"


async def require_empty_builder(tx: Transaction, session_id: str) -> None:
    if await tx.fetch_one(f"SELECT 1 FROM sessions s WHERE s.id=? AND {_HAS_INPUTS}",
                          (session_id, HANDOFF_ADMISSION_CLOSED)):
        raise BuildRefused("Another input has already taken over this application")


@dataclass(frozen=True)
class PendingInputHistory:
    request_id: str
    generation: str
    backend: str
    replay_attempt: str | None


def live_fork_metadata(saved: str | None) -> str | None:
    """The full-copy delivery marker belongs to crash recovery, never a live writer."""
    if not saved or "copy_delivery_pending" not in saved:
        return saved
    try:
        metadata = json.loads(saved)
    except json.JSONDecodeError:
        return saved
    if not isinstance(metadata, dict) or metadata.get("copy_delivery_pending") is not True:
        return saved
    del metadata["copy_delivery_pending"]
    return json.dumps(metadata)


def _decode_session(row: Any) -> dict[str, Any]:
    result = dict(zip((*_SESSION_COLUMNS, "ticket_batch_request_id"), row, strict=True))
    result["rewind_binding"] = RewindBinding.read(result["rewind_device"], result["rewind_inode"],
                                                   result["app_device"], result["app_inode"])
    result["archived"] = bool(result["archived"])
    result["fork_needs_replay"] = bool(result["fork_needs_replay"])
    result["origin"] = result["origin"] or "user"
    result["backend"] = result["backend"] or "claude-code"
    return result


def transcript_result_content(message_type: str, content: Any, terminal_request_id: str | None = None) -> Any:
    """Expose a ticket supplement only from an Owner-bound terminal."""
    if (message_type == "result" and isinstance(content, dict) and "ticket_supplement" in content
            and (terminal_request_id is None or content.get("request_id") != terminal_request_id)):
        return {key: value for key, value in content.items() if key != "ticket_supplement"}
    return content


def _public_message_input(kind: str, terminal_request_id: str | None, tool_input: Any) -> Any:
    controls = {"imported_compact", "imported_acp_answer_group", "imported_acp_input_group"}
    if (kind == "result" and terminal_request_id is not None and isinstance(tool_input, dict)
            and controls.intersection(tool_input)):
        tool_input.pop("imported_compact", None)
        tool_input.pop("imported_acp_answer_group", None)
        tool_input.pop("imported_acp_input_group", None)
        return tool_input or None
    return tool_input


def _decode_message(row: Any, *, retain_import_provenance: bool = False) -> dict[str, Any]:
    content, runtime_metadata, tool_input = decode_message_runtime_fields(
        row[2], row[3], row[14], row[5], terminal_request_id=row[16], role=row[1],
    )
    if not retain_import_provenance:
        tool_input = _public_message_input(row[2], row[16], tool_input)
    if (isinstance(runtime_metadata, dict) and runtime_metadata.get("record") is None
            and "compact_copy_request_id" in runtime_metadata):
        runtime_metadata.pop("compact_copy_request_id")
        runtime_metadata = runtime_metadata or None
    return {
        "seq": row[0], "role": row[1], "type": row[2],
        "content": transcript_result_content(row[2], content, row[16]),
        "tool_name": row[4],
        "tool_input": tool_input,
        "tool_use_id": row[6],
        "is_error": bool(row[7]) if row[7] is not None else None,
        "session_id": row[8], "cost": row[9],
        "attachments": json.loads(row[10]) if row[10] is not None else [],
        "git_head": row[11],
        "git_status_clean": bool(row[12]) if row[12] is not None else None,
        "created_at": row[13],
        "runtime_metadata": runtime_metadata,
        "git_ignored_baseline": row[15],
        "terminal_request_id": row[16],
    }


async def _read_resume_command_audits(
    tx: Transaction, session_id: str, attempts: list[ResumeAuditScope], expired: Callable[[], int],
) -> list[RuntimeHistory | None]:
    """Index saved tool and child facts for the selected older inputs."""
    if not attempts:
        return []
    histories: list[RuntimeHistory | None] = [RuntimeHistory() for _ in attempts]
    rows = await tx.execute(*acp_resume_audit_query(session_id, attempts))
    try:
        while batch := await rows.fetchmany(64):
            for slot, *row in batch:
                if slot is None or expired():
                    raise OptionalReadBudgetExceeded()
                history = histories[slot]
                if history is not None:
                    try:
                        history.add(inspect_runtime_relation(row, "antigravity-cli"))
                    except RuntimeRecordError:
                        histories[slot] = None
    finally:
        await rows.close()
    return histories


async def _previous_delegation_receipts(
    tx: Transaction, session_id: str, native_id: str, work: set[DelegationAdmission], expired: Callable[[], int],
) -> set[DelegationAdmission]:
    """Resolve old work against its original source before the installed handoff."""
    rows = await tx.fetch_all(*previous_acp_delegation_query(session_id, native_id, work, handoff_input=_HANDOFF_INPUT))
    if len(rows) > 1024:
        raise OptionalReadBudgetExceeded()
    scopes: list[ResumeAuditScope] = []
    for request, terminal_seq, raw in rows:
        if expired() or raw is None:
            raise OptionalReadBudgetExceeded()
        try:
            item = AcpNativeInputEvidence.model_validate_json(raw)
        except ValidationError:
            continue
        if (item.input_id == request and item.state == "accepted" and item.thread_id
                and item.rpc_id and item.connection_generation):
            scopes.append(ResumeAuditScope(request, item.attempt_id, terminal_seq, item.thread_id,
                                           item.rpc_id, item.connection_generation))
    histories = await _read_resume_command_audits(tx, session_id, scopes, expired)
    proved: set[DelegationAdmission] = set()
    for scope, audit in zip(scopes, histories, strict=True):
        if expired():
            raise OptionalReadBudgetExceeded()
        if audit is not None:
            proved.update(audit.acp_delegation_receipts(scope.root, scope.rpc, scope.connection))
    return work & proved


async def _read_acp_resume_exits(
    tx: Transaction, session_id: str, native_id: str, expired: Callable[[], int],
    *, evidence: AcpGroupEvidence | None = None, history_report: AcpHistoryReport | None = None,
    selected: tuple[str, str] | None = None,
) -> dict[str, tuple[dict[str, Any] | None, AcpResumeExit | None, AcpInputGroup | None]] | ResumeAssessment:
    """Read each current terminal and its original group once, even with missing inputs."""
    exits = await tx.execute(*acp_resume_exits_query(session_id, native_id, selected=selected))
    checks: list[tuple[AcpGroupScope, VersionedTerminal | None]] = []
    terminals: dict[str, tuple[dict[str, Any] | None, AcpResumeExit | None, AcpInputGroup | None]] = {}
    try:
        while batch := await exits.fetchmany(64):
            for within_budget, execution_owner, opening, steers, *saved_terminal in batch:
                if not within_budget or expired():
                    raise OptionalReadBudgetExceeded()
                terminal = None
                group = None
                roster = None
                parsed = None
                try:
                    terminal = runtime_fact_row(saved_terminal)
                    parsed = (inspect_runtime_terminal(terminal, "antigravity-cli")
                              if has_versioned_record(terminal["type"], terminal["content"], terminal["runtime_metadata"])
                              else None)
                    group = read_acp_input_group(terminal, "antigravity-cli")
                    if group is not None:
                        if (group.owner_session_id, group.root_session_id) != (session_id, native_id):
                            raise RuntimeRecordError()
                        validate_acp_input_group_opening(group, terminal, opening, execution_owner=execution_owner)
                        # Once the opening is proved, a failed member or exit
                        # check still leaves a roster for the handoff report.
                        roster = AcpGroupScope.from_input_group(terminal, group)
                    exit = validate_acp_resume_exit_terminal(terminal, "antigravity-cli", parsed=parsed)
                    if group is not None:
                        validate_acp_input_group_members(group, exit, terminal, opening, steers)
                    elif exit is not None:
                        validate_acp_exit_group(exit, terminal, session_id, opening, steers)
                except AcpExitOpeningMissing:
                    assert terminal is not None  # A checked terminal was passed to the group validator.
                    return ResumeAssessment(native_id, "input_unconfirmed", terminal["terminal_request_id"],
                                            terminal["tool_input"]["attempt_context"]["attempt_id"], ("input_delivery",))
                except (ValueError, TypeError, RecursionError):
                    if roster is not None and history_report is not None:
                        history_report.add_unverified_group(session_id, roster)
                    exit = group = None
                # A group can be replayed without an exit or a final answer.
                # The input roster still requires its original message links.
                if parsed is not None and parsed.acp_steer_writes:
                    checks.append((AcpGroupScope.from_terminal(parsed), parsed))
                elif roster is not None and group is not None:
                    checks.append((roster, None))
                terminals[saved_terminal[-1]] = terminal, exit, group
    finally:
        await exits.close()
    # Receipt order alone cannot rule out a message bound to a different
    # opening. Use the same prefix for resume, history and notice projection.
    if checks:
        try:
            if evidence is None:
                scopes = [scope for scope, _ in checks]
                evidence = await bounded_acp_group_evidence(tx, session_id, max(s.seq for s in scopes), scopes=scopes)
            for scope, answer in checks:
                if expired():
                    raise OptionalReadBudgetExceeded()
                _, _, original = terminals[scope.request]
                issue = acp_group_input_issue(answer, session_id, evidence) if answer is not None else None
                if issue is None and original is not None:
                    issue = evidence.original_group_issue(scope)
                if issue == "member" and history_report is not None:
                    # The opening is proved, but no member of this group may
                    # supply installation evidence. Report the uncertainty
                    # without conflating a known conflict with a partial read.
                    history_report.add_unverified_group(session_id, scope)
                    terminals[scope.request] = None, None, None
                elif issue is not None:
                    return ResumeAssessment(native_id, "input_unconfirmed", scope.request, scope.attempt, ("input_delivery",))
        except (ValueError, TypeError, KeyError, RecursionError):
            return ResumeAssessment(native_id, "input_unconfirmed", missing_evidence=("input_delivery",))
    return terminals


async def retained_history_roots(tx: Transaction, session_id: str, through_seq: int) -> list[str]:
    """Only retained original inputs may select a root for verification."""
    rows = await tx.fetch_all(
        "SELECT json_extract(t.tool_input,'$.acp_input_group.root_session_id') AS root "
        "FROM messages u JOIN client_submissions i ON i.session_id=u.session_id AND i.request_id="
        "CASE WHEN json_valid(u.tool_input) THEN CASE WHEN json_type(u.tool_input,'$.copied_input') IS NULL "
        "THEN json_extract(u.tool_input,'$.request_context.request_id') END END "
        "JOIN messages t ON t.session_id=i.session_id AND t.terminal_request_id=i.execution_owner "
        "WHERE u.session_id=? AND u.role='user' AND u.type='text' AND u.seq<=? AND "
        "CASE WHEN json_valid(t.tool_input) THEN "
        "json_type(t.tool_input,'$.acp_input_group.root_session_id')='text' END "
        "GROUP BY root ORDER BY max(u.seq) DESC", (session_id, through_seq),
    )
    return [row[0] for row in rows]


async def _read_acp_history_members(
    tx: Transaction, session_id: str, root: str, after_seq: int | None, expired: Callable[[], int],
    *, history_report: AcpHistoryReport | None = None, selected_attempt: tuple[str, str] | None = None,
) -> dict[str, AcpHistoryMember] | None:
    terminals = await _read_acp_resume_exits(tx, session_id, root, expired, history_report=history_report,
                                            selected=selected_attempt)
    if isinstance(terminals, ResumeAssessment):
        return None
    selected = {input_id: (terminal, group) for owner, (terminal, _, group) in terminals.items()
                if terminal is not None and group is not None
                for input_id in (owner, *group.steer_writes)}
    if not selected:
        return {}
    bindings = (session_id, json.dumps(list(selected)))
    if selected_attempt is not None:
        size, = await tx.fetch_one(
            "SELECT total(length(CAST(payload AS BLOB))) FROM client_submissions "
            "WHERE session_id=? AND request_id IN (SELECT value FROM json_each(?))", bindings,
        )
        if size > 1024 * 1024:
            raise OptionalReadBudgetExceeded()
    rows = await tx.fetch_all(
        "SELECT i.request_id,i.execution_owner,i.payload,i.native_inputs,EXISTS("
        "SELECT 1 FROM messages m WHERE m.session_id=i.session_id AND m.role='user' AND m.type='text' "
        "AND m.seq<=? AND CASE WHEN json_valid(m.tool_input) "
        "THEN json_extract(m.tool_input,'$.request_context.request_id')=i.request_id "
        "AND json_type(m.tool_input,'$.copied_input') IS NULL END) "
        "FROM client_submissions i WHERE i.session_id=? AND i.request_id IN (SELECT value FROM json_each(?))",
        (after_seq, *bindings),
    )
    members: dict[str, AcpHistoryMember] = {}
    for input_id, owner, payload, raw_native, retained in rows:
        if expired():
            raise OptionalReadBudgetExceeded()
        terminal, group = selected[input_id]
        if owner != terminal["terminal_request_id"]:
            continue
        evidence = _original_group_history_input(input_id, owner, terminal, group, payload, raw_native)
        if evidence is None:
            continue
        item, installation = evidence
        members[input_id] = AcpHistoryMember(
            owner, item.attempt_id, installation, bool(retained) or after_seq is None, item.stop_reason is not None,
        )
    return members


def _original_group_history_input(
    input_id: str, owner: str, terminal: dict[str, Any], group: AcpInputGroup, payload: str, raw_native: str,
) -> tuple[AcpNativeInputEvidence, AcpHistoryInstallation | None] | None:
    attempt = terminal["tool_input"]["attempt_context"]["attempt_id"]
    entries = [decode_native_input(raw) for raw in json.loads(raw_native)]
    inputs = [item for item in entries if isinstance(item, AcpNativeInputEvidence) and item.attempt_id == attempt
              and item.input_id == input_id and (item.owner_request_id or item.input_id) == owner
              and item.state in {"accepted", "unknown"} and item.steer_contract == group.contract
              and (item.thread_id, item.connection_generation) == (group.root_session_id, group.connection_generation)
              and (item.kind == "start" and item.rpc_id == group.rpc_id
                   or item.kind == "steer" and item.rpc_id != group.rpc_id
                   and group.steer_writes.get(input_id) == item.write_order)]
    if len(inputs) != 1:
        return None
    installation = read_acp_history_installation(payload, entries)
    if installation is not None:
        require_acp_history_group(installation, group, attempt, inputs[0])
    return inputs[0], installation


async def _project_acp_history(
    tx: Transaction, session_id: str, inputs: dict[int, dict[str, Any]], *, backend: str, through_id: int | None = None,
) -> dict[int, dict[str, Any]]:
    requests = {fields["request_context"]["request_id"]: seq for seq, fields in inputs.items()
                if ("copied_input" not in fields or (isinstance(fields["copied_input"], dict)
                    and fields["copied_input"].get("source_session_id") == session_id))
                and validate_acp_history_observation(fields, backend) is None and isinstance(fields.get("request_context"), dict)
                and isinstance(fields["request_context"].get("request_id"), str)}
    if not requests:
        return {}
    originals = {row[0]: row[1:] for row in await tx.fetch_all(
        "SELECT request_id,execution_owner,payload,native_inputs FROM client_submissions WHERE session_id=? "
        "AND request_id IN (SELECT value FROM json_each(?))",
        (session_id, json.dumps(list(requests))),
    )}
    # Locate the same roster on a single correction page as in a full copy.
    # These claims can retain a warning, never confirm installation.
    claims = {}
    for key, message_seq in requests.items():
        owner, _, native = originals.get(key, (None, None, None))
        claims[key] = acp_history_group_claims(key, message_seq, inputs[message_seq], owner, native)
    owners = {request for routes in claims.values() for request, _ in routes}
    terminals = (runtime_fact_row(row) for row in await tx.fetch_all(
        f"SELECT {FACT_COLUMNS} FROM messages m WHERE m.session_id=? AND m.terminal_request_id IN (SELECT value FROM json_each(?)) "
        "AND (? IS NULL OR m.id<=?) "
        "AND CASE WHEN json_valid(m.tool_input) THEN json_type(m.tool_input,'$.acp_input_group')='object' END",
        (session_id, json.dumps(sorted(owners)), through_id, through_id),
    ))
    groups = {terminal["terminal_request_id"]: (terminal, group) for terminal in terminals
              if (group := read_acp_input_group(terminal, backend)) is not None and group.owner_session_id == session_id}
    if not groups:
        return {}
    scopes = [AcpGroupScope.from_input_group(*pair) for pair in groups.values()]
    # Use the same source prefix as strict history reads. The size of an
    # export page must not change another group's installation state.
    index = AcpGroupEvidence(*await _read_acp_group_evidence(tx, session_id, scopes, through_id))
    verified = {owner for owner, pair in groups.items() if index.can_project_installation(*pair)}
    projected = {}
    for scope in scopes:
        owner = scope.request
        terminal, group = groups[owner]
        for input_id in (owner, *group.steer_writes):
            seq = requests.get(input_id)
            if seq is None or seq >= scope.seq:
                continue
            if (owner, None) not in claims[input_id] and (owner, scope.attempt) not in claims[input_id]:
                continue
            original = originals.get(input_id)
            # Retain the roster's warning even if a damaged receipt cannot
            # prove the member's installation or its current ledger owner.
            installation = None
            if owner in verified and original is not None and original[0] == owner:
                evidence = _original_group_history_input(input_id, owner, terminal, group, original[1], original[2])
                if evidence is None:
                    continue
                _, installation = evidence
            observation = AcpHistoryObservation(
                version=1, source_session_id=session_id, request_id=input_id, attempt_id=scope.attempt,
                state=installation.state if installation is not None else "unknown",
            )
            projected[seq] = inputs[seq] | {"acp_history_observation": observation.model_dump()}
    return projected


async def _assess_resume_snapshot(
    tx: Transaction, session_id: str, native_id: str, proof: ResumeInputProof, expired: Callable[[], int],
    *, delivery_notices: dict[str, tuple[dict[str, Any], AcpInputGroup]] | None = None,
    evidence: AcpGroupEvidence | None = None,
) -> ResumeAssessment:
    terminals = await _read_acp_resume_exits(tx, session_id, native_id, expired, evidence=evidence)
    if isinstance(terminals, ResumeAssessment):
        return terminals
    invalid_exit = next((request for request, (_, exit, _) in terminals.items() if exit is None), None)
    entries = await tx.execute(*acp_resume_inputs_query(session_id, native_id, proof.transport, terminals))
    legacy_attempts: list[ResumeAuditScope] = []
    ordered_inputs: set[tuple[str, str, int]] = set()
    try:
        while batch := await entries.fetchmany(64):
            for value, request, operation, delivery, installation, *saved_terminal in batch:
                if value is None or expired():
                    raise OptionalReadBudgetExceeded()
                terminal_owner = saved_terminal[-1]
                try:
                    input_fact = AcpNativeInputEvidence.model_validate_json(value)
                except (ValueError, TypeError, RecursionError):
                    return ResumeAssessment(native_id, "input_unconfirmed", terminal_owner or request,
                                            missing_evidence=("input_delivery",))
                slot = input_fact.ordered_slot
                if slot is not None:
                    if slot in ordered_inputs:
                        return ResumeAssessment(native_id, "input_unconfirmed", input_fact.owner_request_id or request,
                                                input_fact.attempt_id, ("input_delivery",))
                    ordered_inputs.add(slot)
                if terminal_owner is not None and terminal_owner not in terminals:
                    try:
                        terminal = runtime_fact_row(saved_terminal)
                    except (ValueError, TypeError, RecursionError):
                        terminal = None
                    terminals[terminal_owner] = terminal, None, None
                terminal, exit, group = terminals.get(terminal_owner, (None, None, None))
                candidate = proof.assess(native_id, SavedResumeInput(
                    request_id=request, operation=operation, delivery_state=delivery, installation_required=bool(installation),
                    input=input_fact, terminal=terminal, resume_exit=exit, input_group=group,
                ))
                if isinstance(candidate, ResumeAuditScope):
                    legacy_attempts.append(candidate)
                    if len(legacy_attempts) > 1024:
                        raise OptionalReadBudgetExceeded()
                elif candidate.risk is not None:
                    return candidate
                elif (delivery_notices is not None and group is not None and terminal is not None
                      and input_fact.state == "unknown" and input_fact.stop_reason == "end_turn"
                      and delivery == "unknown" and not installation):
                    # Provisional until the whole history, including legacy effects, has passed.
                    delivery_notices[request] = terminal, group
    finally:
        await entries.close()
    if expired():
        raise OptionalReadBudgetExceeded()
    if invalid_exit is not None:
        return ResumeAssessment(native_id, "input_unconfirmed", invalid_exit, missing_evidence=("input_delivery",))
    audits = await _read_resume_command_audits(tx, session_id, legacy_attempts, expired)
    if not legacy_attempts:
        return ResumeAssessment(native_id)
    requests = {item.request_id for item in legacy_attempts}
    bg_starts = await read_resume_bg_starts(tx, session_id, requests)
    try:
        delegation_starts, unattributed = await read_delegation_admissions(tx, session_id, requests)
    except (ValueError, RecursionError):
        return ResumeAssessment(native_id, "effects_unconfirmed", missing_evidence=("effect_settlement",))
    for scope, audit in zip(legacy_attempts, audits, strict=True):
        if expired():
            raise OptionalReadBudgetExceeded()
        checked, receipts = proof.assess_audit(scope, audit, bg_starts.get(scope.request_id, set()),
                                               delegation_starts.get(scope.request_id, set()))
        if checked.risk is not None:
            return checked
        unattributed.difference_update(receipts)
    if unattributed:
        unattributed.difference_update(await _previous_delegation_receipts(tx, session_id, native_id, unattributed, expired))
    if expired():
        raise OptionalReadBudgetExceeded()
    if unattributed:
        return ResumeAssessment(native_id, "effects_unconfirmed", missing_evidence=("effect_settlement",))
    return ResumeAssessment(native_id)


async def bounded_acp_group_evidence(
    tx: Transaction, session_id: str, through_seq: int, *, scopes: list[AcpGroupScope] | None = None,
) -> AcpGroupEvidence:
    """Scope selection and resume to original groups and competing claims. Notices need the whole prefix."""
    if scopes is None:
        messages, bindings = acp_group_message_evidence_query(session_id, through_seq)
        receipts = ACP_GROUP_SUBMISSIONS_SQL
        params: tuple[str, ...] = (session_id,)
    else:
        messages, bindings, receipts, params = _acp_group_queries(session_id, scopes)
    # Preflight the exact projections in this transaction. A truncated
    # index could hide a conflicting opening or a second member claim.
    count, size = await tx.fetch_one(
        f"WITH evidence(seq,metadata,fields,terminal) AS ({messages}) "
        "SELECT count(*),total(coalesce(length(CAST(metadata AS BLOB)),0)"
        "+coalesce(length(CAST(fields AS BLOB)),0)+coalesce(length(CAST(terminal AS BLOB)),0)) FROM evidence",
        bindings,
    )
    inputs, input_size = await tx.fetch_one(
        f"WITH receipts(request,owner,raw) AS ({receipts}) "
        "SELECT count(*),total(length(CAST(request AS BLOB))+coalesce(length(CAST(owner AS BLOB)),0)"
        "+coalesce(length(CAST(raw AS BLOB)),0)) FROM receipts", params,
    )
    if count + inputs > 4096 or size + input_size > 1024 * 1024:
        raise OptionalReadBudgetExceeded()
    try:
        return AcpGroupEvidence(await tx.fetch_all(messages, bindings), await tx.fetch_all(receipts, params))
    except (ValueError, TypeError, KeyError, RecursionError):
        raise RuntimeRecordError() from None


async def acp_quiet_deliveries(tx: Transaction, session_id: str) -> set[tuple[str, str]]:
    try:
        async with tx.optional_read(0.75) as expired:
            return await read_quiet_deliveries(tx, session_id, expired)
    except OptionalReadBudgetExceeded:
        return set()


async def read_quiet_deliveries(
    tx: Transaction, session_id: str, expired: Callable[[], int], *, evidence: AcpGroupEvidence | None = None,
) -> set[tuple[str, str]]:
    """Project only the delivery notice within the caller's optional read budget."""
    from ..harness.antigravity_resume import AcpResumeInputProof

    candidates: dict[str, tuple[dict[str, Any], AcpInputGroup]] = {}
    try:
        row = await tx.fetch_one(
            "SELECT claude_session_id FROM sessions WHERE id=? AND backend='antigravity-cli' "
            "AND EXISTS(SELECT 1 FROM client_submissions i WHERE i.session_id=sessions.id "
            "AND i.execution_state='unknown' AND i.reason_code='input_acceptance_unknown')", (session_id,),
        )
        if not row or not row[0]:
            return set()
        assessment = await _assess_resume_snapshot(
            tx, session_id, row[0], AcpResumeInputProof(), expired, delivery_notices=candidates, evidence=evidence,
        )
        if assessment.risk or assessment.read_budget_exceeded or not candidates:
            return set()
        terminals = {record["seq"]: record for record, _ in candidates.values()}
        valid = set()
        remaining = 1024 * 1024
        for seq, record in terminals.items():
            if expired():
                raise OptionalReadBudgetExceeded()
            parsed = inspect_runtime_terminal(record, "antigravity-cli")
            answer = parsed.fact.answer
            if parsed.acp_answer_group is None or parsed.invalid_reference or answer is None:
                continue
            query, params = answer_bodies_query(session_id, answer.message_seqs)
            size, = await tx.fetch_one(
                "SELECT total(coalesce(length(CAST(content AS BLOB)),0)+coalesce(length(CAST(tool_input AS BLOB)),0)"
                f"+coalesce(length(CAST(runtime_metadata AS BLOB)),0)) FROM ({query})", params,
            )
            remaining -= int(size)
            if remaining < 0:
                return set()
            bodies = await tx.fetch_all(query, params)
            if committed_versioned_result(parsed.outcome.request_id, parsed, None, bodies).missing is None:
                valid.add(seq)
        quiet = set()
        # A receiving handoff can finish successfully even if the optional
        # history probe stopped. Its member still needs its own installation.
        query = (
            "SELECT i.request_id,i.execution_owner,i.payload,i.native_inputs,"
            "json_extract(o.payload,'$.source')='handoff' "
            "FROM client_submissions i JOIN client_submissions o ON o.session_id=i.session_id "
            "AND o.request_id=i.execution_owner WHERE i.session_id=? AND i.execution_state='unknown' "
            "AND i.reason_code='input_acceptance_unknown' AND i.request_id IN (SELECT value FROM json_each(?))"
        )
        bindings = (session_id, json.dumps(list(candidates)))
        payload_size, = await tx.fetch_one(
            f"SELECT total(length(CAST(payload AS BLOB))) FROM ({query})", bindings,
        )
        if payload_size > remaining or expired():
            return set()
        for request, owner, payload, native, requires_history in await tx.fetch_all(query, bindings):
            if expired():
                raise OptionalReadBudgetExceeded()
            record, group = candidates[request]
            if record["seq"] not in valid or record["terminal_request_id"] != owner:
                continue
            try:
                original = _original_group_history_input(request, owner, record, group, payload, native)
            except ValueError:
                continue
            if original is None:
                continue
            item, installation = original
            if not requires_history or installation is not None and installation.state == "confirmed":
                quiet.add((request, item.attempt_id))
        return quiet
    except (OptionalReadBudgetExceeded, ValueError, TypeError, KeyError, RecursionError):
        return set()


def _acp_group_queries(
    session_id: str, scopes: list[AcpGroupScope], through_id: int | None = None,
) -> tuple[str, dict[str, Any], str, tuple[str, ...]]:
    # Filter on independent identity claims, including duplicate JSON keys.
    # Requiring a well-formed binding here would hide the conflicting rows
    # that the prefix verifier is responsible for rejecting.
    owners = {s.request for s in scopes}
    ids = owners | {key for s in scopes for key in s.writes or {}}
    rpcs = {s.rpc for s in scopes if s.rpc is not None}
    messages, bindings = acp_group_message_evidence_query(session_id, max(s.seq for s in scopes), through_id)
    bindings["identities"] = json.dumps(sorted(ids | rpcs))
    messages = f"""
        WITH prefix(seq,metadata,fields,terminal) AS ({messages}),
             identities AS MATERIALIZED (SELECT value FROM json_each(:identities))
        SELECT * FROM prefix
        WHERE CASE WHEN metadata IS NOT NULL THEN CASE WHEN json_valid(metadata) THEN EXISTS (
            SELECT 1 FROM json_tree(metadata) WHERE key IN ('request_id','input_group_id') AND atom IN identities
        ) ELSE 1 END END
        OR CASE WHEN fields IS NOT NULL THEN CASE WHEN json_valid(fields) THEN EXISTS (
            SELECT 1 FROM json_tree(fields)
            WHERE key IN ('request_id','input_id','input_group_id','owner_request_id','execution_owner') AND atom IN identities
        ) ELSE 1 END END ORDER BY seq
    """
    receipts = ACP_GROUP_SUBMISSIONS_SQL + """
        AND (request_id IN (SELECT value FROM json_each(?)) OR execution_owner IN (SELECT value FROM json_each(?))
             OR (native_inputs<>'[]' AND EXISTS (
                 SELECT 1 FROM json_tree(native_inputs)
                 WHERE key='owner_request_id' AND atom IN (SELECT value FROM json_each(?))
             )))
    """
    requests = json.dumps(sorted(owners))
    return messages, bindings, receipts, (session_id, json.dumps(sorted(ids)), requests, requests)


async def _read_acp_group_evidence(
    tx: Transaction, session_id: str, scopes: list[AcpGroupScope], through_id: int | None = None,
) -> tuple[list[Any], list[Any]]:
    messages, bindings, receipts, params = _acp_group_queries(session_id, scopes, through_id)
    return await tx.fetch_all(messages, bindings), await tx.fetch_all(receipts, params)


async def _read_history_rows(
    tx: Transaction, session_id: str, rows: list[Any], *, through_id: int | None = None,
    include_terminal_identity: bool = False,
    tool_context: SavedToolContext | None = None,
    context_before_seq: int | None = None,
    acp_invocations: set[int] | None = None,
    unavailable_replies: set[str] | None = None,
) -> list[dict[str, Any]]:
    await require_message_relations(tx)
    try:
        # Callers hand over their ordered list. Release each encoded body as
        # it is decoded, without splitting the subsequent snapshot-wide audit.
        for index, row in enumerate(rows):
            rows[index] = _decode_message(row, retain_import_provenance=True)
        messages: list[dict[str, Any]] = rows
    except (ValueError, TypeError, RecursionError):
        raise RuntimeRecordError() from None
    versioned = []
    response_terminals = []
    history_observations = []
    for message in messages:
        if has_versioned_record(message["type"], message["content"], message["runtime_metadata"]):
            versioned.append(message)
        elif message["type"] == "result" and has_native_response_evidence(message["tool_input"]):
            response_terminals.append(message)
        if (message["role"] == "user" and message["type"] == "text"
                and isinstance(message["tool_input"], dict) and "acp_history_observation" in message["tool_input"]):
            history_observations.append(message["tool_input"])
    invocation_cards: dict[tuple[str, str, str], list[int]] = {}
    if acp_invocations is not None:
        for message in messages:
            if message["type"] == "native_subagent" and not has_versioned_record(
                message["type"], message["content"], message["runtime_metadata"],
            ):
                scope = unbound_invocation_scope(history_message(message))
                if scope is not None:
                    invocation_cards.setdefault(scope, []).append(message["seq"])
    if versioned or response_terminals or invocation_cards or history_observations:
        binding = await tx.fetch_one("SELECT backend FROM sessions WHERE id=?", (session_id,))
        backend = binding[0] if binding is not None else ""
        for message in response_terminals:
            validate_native_response_terminal(message, backend)
        for fields in history_observations:
            validate_acp_history_observation(fields, backend)
    if versioned:
        history = RuntimeHistory()
        page: list[RuntimeFact] = []
        group_terminals: list[tuple[VersionedTerminal, dict[str, Any], int]] = []
        display = tool_context is not None or unavailable_replies is not None
        for message in versioned:
            if message["type"] != "result":
                page.append(inspect_runtime_fact(message, backend))
                continue
            terminal = inspect_runtime_terminal(message, backend)
            if terminal.invalid_reference and not (display and terminal.acp_steer_writes):
                raise RuntimeRecordError()
            if terminal.needs_acp_input_check:
                group_terminals.append((terminal, message, len(page)))
            page.append(terminal.fact)
        if group_terminals:
            scopes = [AcpGroupScope.from_terminal(t) for t, _, _ in group_terminals]
            raw_evidence = await _read_acp_group_evidence(tx, session_id, scopes, through_id)
            try:
                evidence = AcpGroupEvidence(*raw_evidence)
                for terminal, message, slot in group_terminals:
                    issue = acp_group_input_issue(terminal, session_id, evidence)
                    if issue == "opening":
                        raise RuntimeRecordError("input_unconfirmed")
                    if issue is None and not terminal.invalid_reference:
                        continue
                    if not display or terminal.outcome.status != "success":
                        raise RuntimeRecordError("answer_reference_invalid")
                    # The verified opening still owns its outcome. Keep the
                    # transcript, but never select this group's text as a reply.
                    page[slot] = replace(terminal.fact, answer=None)
                    if unavailable_replies is not None:
                        unavailable_replies.add(terminal.outcome.request_id)
                    message["content"] = {
                        **message["content"], "final_answer": None, "recording_integrity": "incomplete",
                        "recording_issues": {**terminal.outcome.recording_issues, "native_input_group_incomplete": 1},
                    }
                    message["tool_input"] = {key: value for key, value in message["tool_input"].items()
                                             if key not in {"acp_answer_group", "acp_resume_exit"}}
            except RuntimeRecordError:
                raise
            except (ValueError, TypeError, KeyError, RecursionError):
                raise RuntimeRecordError() from None
        for fact in page:
            history.add(fact)
        body_seqs = {seq for fact in page if fact.answer is not None
                     for seq in fact.answer.message_seqs if seq not in history.facts}
        if body_seqs:
            for raw in await tx.fetch_all(*answer_bodies_query(session_id, body_seqs, through_id)):
                history.add(inspect_runtime_fact(runtime_fact_row(raw), backend))
        if (relations := related_facts_query(session_id, page, through_id)) is not None:
            for raw in await tx.fetch_all(*relations):
                if raw[0] is None:
                    if raw[1] == "invalid":
                        raise RuntimeRecordError()
                    raise RuntimeRecordReadBudgetExceeded()
                if raw[0] not in history.facts:
                    history.add(inspect_runtime_relation(raw, backend))
        command_queries = history.check_relations(page)
        if (launch_query := command_launch_facts_query(session_id, command_queries, through_id)) is not None:
            launches = RuntimeHistory()
            for raw in await tx.fetch_all(*launch_query):
                if raw[0] is None:
                    if raw[1] == "invalid":
                        raise RuntimeRecordError()
                    raise RuntimeRecordReadBudgetExceeded()
                launches.add(inspect_runtime_relation(raw, backend))
            launches.check_command_queries(command_queries)
        if tool_context is not None and backend == BackendKind.antigravity_cli:
            await _read_tool_context(tx, session_id, history, page, messages, tool_context,
                                     through_id=through_id, before_seq=context_before_seq)
    if acp_invocations is not None and invocation_cards and backend == BackendKind.antigravity_cli:
        evidence = await tx.fetch_all(*acp_invocation_tools_query(session_id, invocation_cards, through_id))
        acp_invocations.update(proved_acp_invocation_cards(evidence, invocation_cards))
    for message in messages:
        message["tool_input"] = _public_message_input(message["type"], message["terminal_request_id"], message["tool_input"])
        if not include_terminal_identity:
            message.pop("terminal_request_id")
    return messages


async def _read_tool_context(
    tx: Transaction, session_id: str, history: RuntimeHistory, page: list[RuntimeFact],
    messages: list[dict[str, Any]], context: SavedToolContext, *,
    through_id: int | None, before_seq: int | None,
) -> None:
    """Select the opening, settlement and last writer of each field at the page boundary."""
    tool_kinds = {"tool_use", "tool_result", "tool_patch"}
    cutoff = max(fact.seq for fact in page) + 1 if before_seq is None else before_seq
    calls = {fact.scope(call) for fact in page if fact.kind in tool_kinds and (call := fact.metadata.tool_call_id) is not None}
    patches: dict[int, tuple[str, str, str]] = {}
    anchors: dict[tuple[str, str, str], dict[str, int]] = {}
    for fact in history.facts.values():
        if (fact.seq >= cutoff or fact.kind not in tool_kinds or (call := fact.metadata.tool_call_id) is None
                or (scope := fact.scope(call)) not in calls):
            continue
        if fact.kind != "tool_patch" or fact.patch_mode == "snapshot":
            kind = "tool_result" if fact.kind == "tool_result" else "opening"
            anchors.setdefault(scope, {})[kind] = fact.seq
        if fact.kind == "tool_patch":
            patches[fact.seq] = scope
    latest: dict[tuple[str, str, str], dict[str, int]] = {
        fact.scope(call): {} for fact in page
        if fact.kind in {"tool_patch", "tool_result"} and (call := fact.metadata.tool_call_id) is not None
    }
    if not patches and not latest:
        return
    if patches:
        fields = await tx.fetch_all(
            "SELECT m.seq,j.key FROM json_each(?) p CROSS JOIN messages m ON m.seq=p.value "
            "CROSS JOIN json_each(CASE WHEN json_valid(m.content) THEN m.content ELSE '{}' END) j "
            "WHERE m.session_id=? AND (? IS NULL OR m.id<=?) "
            "AND j.key IN ('name','raw_input','raw_output','content') ORDER BY m.seq",
            (json.dumps(sorted(patches)), session_id, through_id, through_id),
        )
        for seq, field in fields:
            latest.setdefault(patches[seq], {})[field] = seq
    dependencies = {scope: sorted(set(anchors.get(scope, {}).values()) | set(owners.values()))
                    for scope, owners in latest.items()}
    selected = {seq for seqs in dependencies.values() for seq in seqs}
    bodies = {message["seq"]: message for message in messages if message["seq"] in selected}
    missing = selected - bodies.keys()
    if missing:
        rows = await tx.fetch_all(
            f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE session_id=? AND (? IS NULL OR id<=?) "
            "AND seq IN (SELECT value FROM json_each(?))",
            (session_id, through_id, through_id, json.dumps(sorted(missing))),
        )
        if len(rows) != len(missing) or {row[0] for row in rows} != missing:
            raise RuntimeRecordError()
        bodies.update((row[0], _decode_message(row)) for row in rows)
    for key, seqs in dependencies.items():
        loaded = [bodies[seq] for seq in seqs]
        history.check(inspect_runtime_fact(message, BackendKind.antigravity_cli) for message in loaded)
        context[key] = [history_message(message) for message in loaded]


class AcpHistoryReport:
    """Keep installation observations scoped until projecting the public list of IDs."""

    def __init__(self) -> None:
        self.states: dict[tuple[str, str, str, str], str] = {}
        self.limited = False

    def add(self, session: str, owner: str, attempt: str, member: str, state: str) -> None:
        key = (session, owner, attempt, member)
        if self.states.setdefault(key, state) != state:
            self.states[key] = "conflict"

    def add_unverified_group(self, session: str, scope: AcpGroupScope) -> None:
        for member in (scope.request, *(scope.writes or {})):
            self.add(session, scope.request, scope.attempt, member, "unknown")

    def add_members(self, session: str, members: dict[str, AcpHistoryMember]) -> None:
        for input_id, member in members.items():
            if member.retained:
                self.add(session, member.owner, member.attempt_id, input_id,
                         member.installation.state if member.installation else "unknown")

    def add_saved(self, seq: int, raw: str | bytes) -> None:
        observation = decode_acp_history_observation(raw)
        if observation is None:
            return
        fields = decode_acp_group_user_input(raw.decode(json.detect_encoding(raw)) if isinstance(raw, bytes) else raw)
        member = observation.request_id
        attempt = observation.attempt_id
        origin = observation.source_session_id
        link = acp_steer_link(seq, fields)
        owner = member
        consistent = True
        if link is not None:
            consistent = (link.member_id_valid and link.input_ids == {member} and link.attempts == {attempt}
                          and len(link.requests) == 1 and member not in link.requests and "" not in link.requests)
            if consistent:
                owner = next(iter(link.requests))
        # Typed imports retain the observation and group link without execution credentials.
        if "copied_input" in fields:
            copy = fields["copied_input"]
            context = fields.get("request_context")
            consistent = (consistent and isinstance(context, dict) and context.get("request_id") == member
                          and isinstance(copy, dict) and copy.get("source_session_id") == origin
                          and copy.get("request_id") == member and copy.get("execution_owner") == owner)
            if consistent:
                try:
                    inputs = [decode_native_input(entry) for entry in copy["native_inputs"]]
                    matches = [item for item in inputs if item.attempt_id == attempt and item.input_id == member]
                    consistent = (len(matches) == 1 and isinstance(matches[0], AcpNativeInputEvidence)
                                  and (matches[0].owner_request_id or member) == owner
                                  and matches[0].kind == ("start" if owner == member else "steer")
                                  and matches[0].state in {"accepted", "unknown"})
                except (KeyError, TypeError, ValueError):
                    consistent = False
        self.add(origin, owner, attempt, member, observation.state if consistent else "conflict")

    @property
    def unverified(self) -> list[str] | None:
        if not self.states:
            return None
        return sorted({key[3] for key, state in self.states.items() if state != "confirmed"})


@dataclass(frozen=True)
class ForkMessageSnapshot:
    """The exact copied-input projection to validate and subsequently install.

    Raw SQLite values remain immutable; each reader gets its own decoded view.
    This contains history, never executable input rows or recovery rights.
    """

    parent_id: str
    after_seq: int
    rows: tuple[tuple[Any, ...], ...]
    relations: tuple[ForkMessageClaim, ...]

    @property
    def messages(self) -> list[dict[str, Any]]:
        return [_decode_message(row) for row in self.rows]

    @property
    def acp_history_unverified(self) -> list[str] | None:
        report = AcpHistoryReport()
        for row in self.rows:
            if row[1:3] == ("user", "text") and row[5] is not None:
                report.add_saved(row[0], row[5])
        return report.unverified

    def validate(self, backend: str) -> None:
        def relevant_rows() -> Iterable[dict[str, Any]]:
            for row in self.rows:
                if is_versioned_runtime_fields(row[2], row[3], row[14], row[5], terminal_request_id=row[16]):
                    yield _decode_message(row)
                elif (row[2] == "result" and row[16] is not None
                      and claims_acp_input_group(row[2], row[16], decode_terminal_input(row[5], terminal_request_id=row[16]))):
                    yield _decode_message(row)
                elif row[1:3] == ("user", "text") and row[5] is not None:
                    # Only the user envelope can bear a steer link. The text
                    # body and attachments stay in the original snapshot.
                    yield {"seq": row[0], "role": row[1], "type": row[2],
                           "tool_input": decode_acp_group_user_input(row[5]), "content": None}

        validate_runtime_transcript(relevant_rows(), backend)


async def has_duplicate_message_sequences(tx: Transaction, session_id: str) -> bool:
    unique = await tx.fetch_one("""
        SELECT 1 FROM pragma_index_list('messages') i
        WHERE i.name='messages_unique_sequence' AND i."unique"=1 AND i.partial=0
        AND (SELECT count(*)=2 AND max(seqno=0 AND name='session_id')=1 AND max(seqno=1 AND name='seq')=1
             FROM pragma_index_info(i.name))
    """)
    if unique is not None:
        return False
    # Retained damaged histories still have a storage-ID-preserving export.
    return await tx.fetch_one(
        "SELECT seq FROM messages WHERE session_id=? GROUP BY seq HAVING count(*)>1 LIMIT 1", (session_id,),
    ) is not None


async def _fork_message_snapshot(tx: Transaction, parent_id: str, after_seq: int) -> ForkMessageSnapshot:
    # Keep chain-copy provenance, but require the carrier terminal at this cutoff.
    # Record which Compact terminals require proof independently of the tool input.
    rows = await tx.fetch_all(
        "SELECT m.seq,m.role,m.type,m.content,m.tool_name,CASE WHEN i.request_id IS NULL THEN CASE "
        "WHEN m.role='user' AND m.type='text' AND json_extract(m.tool_input,'$.copied_input.execution_state')='done' "
        "AND t.seq IS NULL THEN json_set(m.tool_input,'$.copied_input.execution_state','unknown') "
        "ELSE m.tool_input END "
        "WHEN m.type='result' THEN json_set(COALESCE(m.tool_input,'{}'),'$.copied_compact',json_object("
        "'request_id',i.request_id,'source_session_id',m.session_id,'native_inputs',json(i.native_inputs))) "
        "ELSE json_set(COALESCE(m.tool_input,'{}'),'$.copied_input',json_object("
        "'request_id',i.request_id,'source_session_id',m.session_id,'execution_owner',i.execution_owner,"
        "'delivery_state',i.delivery_state,'native_inputs',json(i.native_inputs),"
        "'execution_state',CASE WHEN t.seq IS NOT NULL AND i.delivery_state<>'unknown' THEN 'done' "
        "WHEN i.execution_state='done' THEN 'unknown' ELSE i.execution_state END)) END,"
        "m.tool_use_id,m.is_error,m.session_id_ref,m.cost,m.attachments,m.git_head,m.git_status_clean,"
        "m.created_at,CASE WHEN m.type='result' AND i.request_id IS NOT NULL "
        "THEN json_set(COALESCE(m.runtime_metadata,'{}'),'$.compact_copy_request_id',i.request_id) "
        "ELSE m.runtime_metadata END,m.git_ignored_baseline,m.terminal_request_id,"
        "m.type='result' AND i.request_id IS NOT NULL,m.tool_input FROM messages m "
        "LEFT JOIN client_submissions i ON i.session_id=m.session_id AND i.request_id=CASE "
        "WHEN m.role='user' AND m.type='text' AND json_type(m.tool_input,'$.copied_input') IS NULL "
        "AND json_extract(m.tool_input,'$.acp_history_observation.kind') IS NOT 'antigravity_history_installation' "
        "THEN json_extract(m.tool_input,'$.request_context.request_id') "
        "WHEN m.role='system' AND m.type='result' THEN m.terminal_request_id END "
        "AND (m.type='text' OR json_extract(i.payload,'$.operation.kind')='compact') "
        "LEFT JOIN messages t ON t.session_id=m.session_id AND t.type='result' "
        "AND t.terminal_request_id=CASE WHEN i.request_id IS NOT NULL THEN COALESCE(i.execution_owner,i.request_id) "
        "WHEN m.role='user' AND m.type='text' AND json_extract(m.tool_input,'$.copied_input.execution_state')='done' "
        "THEN COALESCE(json_extract(m.tool_input,'$.copied_input.execution_owner'),"
        "json_extract(m.tool_input,'$.copied_input.request_id')) END AND t.seq<=? "
        "AND (i.execution_owner IS NULL OR i.execution_owner=i.request_id OR i.delivery_state='confirmed') "
        "WHERE m.session_id=? AND m.seq<=? ORDER BY m.seq", (after_seq, parent_id, after_seq))
    # The target installs relations by sequence. Prove that mapping against
    # these exact rows even if SQLite's uniqueness constraint is missing.
    if any(previous[0] == current[0] for previous, current in pairwise(rows)):
        raise DuplicateMessageSequences("duplicate_message_sequences")
    # Compact changes runtime metadata. Its frozen replacement must supply its
    # own claims, including any changed byte count. Copied text input provenance
    # changes tool_input, which only participates in native card relations.
    rewritten = {r[0]: (r[0], r[2], r[16], r[4], r[14], r[5], r[3]) for r in rows if r[17]}
    relations = await snapshot_fork_relations(tx, parent_id, after_seq, rewritten)
    binding = await tx.fetch_one("SELECT backend FROM sessions WHERE id=?", (parent_id,))
    backend = binding[0] if binding is not None else ""
    for row in rows:
        if row[1:3] == ("user", "text") and row[18] is not None:
            decode_acp_history_observation(row[18], backend)
    projection = (await _project_acp_history(tx, parent_id, {
        row[0]: fields
        for row in rows if row[1:3] == ("user", "text") and row[5] is not None
        and isinstance(fields := decode_acp_group_user_input(row[5]), dict)
    }, backend=backend) if supports_acp_history(backend) else {})
    frozen = tuple((*row[:5], json.dumps(projection[row[0]]) if row[0] in projection else row[5], *row[6:17]) for row in rows)
    return ForkMessageSnapshot(parent_id, after_seq, frozen, relations)

# A persisted round is usable only through its actual surviving relationship.
# IS also matches the pre-account installation's NULL owner exactly.
_DELEGATION_RELATION = (
    "FROM sessions child "
    "JOIN sessions parent ON parent.id = child.parent_session_id "
    "JOIN agents target ON target.id = child.agent_id "
    "WHERE child.origin = 'delegation' "
    "AND parent.user_id IS child.user_id AND target.user_id IS child.user_id "
)


@dataclass(frozen=True)
class SessionRelation:
    agent_id: str | None
    user_id: str | None
    origin: str
    parent_session_id: str | None


class DelegationWorkPending(Exception):
    """A newly admitted input prevents the candidate from sealing its work."""


@dataclass(frozen=True)
class _SavedResultHead:
    backend: str
    request_id: str
    row: Any
    delivery_unknown: bool


async def delegation_consumption(
    tx: Transaction, session_id: str, work_id: str, children: set[str], candidate: str | None,
) -> tuple[set[str], bool]:
    """Derive processing from original inputs and their committed carriers.

    Neither a child terminal nor an arbitrary successful parent request proves
    that a queued return was processed. Inline inputs name their actual carrier.
    """
    rows = await tx.fetch_all(
        "SELECT i.request_id,i.execution_owner,i.delivery_state,i.native_inputs,"
        "m.terminal_request_id,json_extract(i.payload,'$.delivery_id') "
        "FROM client_submissions i LEFT JOIN messages m ON m.session_id=i.session_id "
        "AND m.terminal_request_id=i.execution_owner "
        "WHERE i.session_id=? AND json_extract(i.payload,'$.work_id')=? "
        "AND json_extract(i.payload,'$.source')='delegation' "
        "ORDER BY json_extract(i.payload,'$.order'),i.created_at,i.request_id", (session_id, work_id))
    consumed = set()
    all_processed = bool(rows)
    for request, carrier, delivery, native, terminal, identity in rows:
        processed = (terminal is not None and delivery != "unknown"
                     and (carrier == request or delivery == "confirmed")
                     and (not json.loads(native) or delivery == "confirmed"))
        all_processed &= processed
        if processed and isinstance(identity, str) and identity.startswith("agent-terminal:"):
            consumed.add(identity.removeprefix("agent-terminal:"))
    remaining = children - consumed
    return remaining, bool(not remaining and all_processed and rows[-1][1] == candidate)


async def insert_session(tx: Transaction, record: dict[str, Any]) -> None:
    """Insert a prepared session within its owning admission transaction."""
    await require_agent_not_deleting(tx, record.get("agent_id"))
    columns = ("id", "name", "working_dir", "created_at", "claude_session_id", "credential_id",
               "agent_id", "origin", "backend", "parent_session_id", "delegation_request", "app_id", "user_id",
               "defaults_source", "model", "reasoning_effort", "service_tier", "fork_metadata", "app_role")
    await tx.execute(
        f"INSERT INTO sessions ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
        tuple(record.get(column, "agent") if column == "defaults_source" else record.get(column) for column in columns),
    )


async def can_follow_carrier(
    tx: Transaction, session_id: str, request: str, owner: str, delivery: str, *, acp: bool, native_inputs: str | None,
) -> bool:
    """Only a confirmed inline input may use the carrier result. ACP group members own no result."""
    if delivery != "confirmed":
        return False
    if not acp:
        return True
    if native_inputs is not None and blocks_acp_steer_result(native_inputs, request, owner):
        return False
    return await tx.fetch_one("""
        SELECT 1 FROM messages WHERE session_id=? AND role='user' AND type='text'
        AND CASE WHEN json_valid(tool_input) THEN
            json_extract(tool_input,'$.request_context.request_id')=?
            AND (json_type(tool_input,'$.native_steer_group')='object'
                 OR json_type(tool_input,'$.native_steer')='true') END
        LIMIT 1
    """, (session_id, request)) is None


class ApplicationEntryChanged(Exception):
    """A bound application's directory or entrypoint changed before session retirement committed."""


@dataclass(frozen=True)
class ApplicationEntryCheck:
    """Pre-checked filesystem state for converging one building app after retirement."""

    app_id: str
    user_id: str
    session_id: str
    app_dir: str
    entrypoint: str
    built: bool
    icon_src: str | None
    updated_at: str

    def matches(self, row: dict[str, Any]) -> bool:
        return (self.app_id == row["id"] and self.user_id == row["user_id"] and self.session_id == row["session_id"]
                and self.app_dir == row["app_dir"] and self.entrypoint == row["entrypoint"])

    async def apply(self, tx: Transaction, *, unbound: bool) -> None:
        await tx.execute(
            "UPDATE applications SET status=?,error=?,icon_src=?,updated_at=? "
            "WHERE id=? AND session_id IS ? AND deletion IS NULL AND status='building'",
            ("ready" if self.built else "failed", None if self.built else f"{self.entrypoint} is unavailable.",
             self.icon_src, self.updated_at, self.app_id, None if unbound else self.session_id),
        )


async def _delete_session_row(tx: Transaction, session_id: str, *, initializing_fork: bool = False) -> bool:
    if await tx.fetch_one("SELECT 1 FROM schedules WHERE active_session_id=? LIMIT 1", (session_id,)):
        raise ScheduleFireDeletionPending("A schedule is still reconciling an original fire in this session")
    history = await tx.fetch_one(
        "SELECT 1 FROM schedules WHERE last_run_session_id=? OR last_unknown_session_id=? LIMIT 1",
        (session_id, session_id),
    )
    await preserve_deleted_delegation_admissions(tx, session_id)
    if owner := await writer_application(tx, session_id):
        await retain_delegated_roles(tx, session_id, owner[0])
    allowed = "origin='fork' AND fork_status='initializing'" if initializing_fork else published_session()
    deleted = await tx.execute(f"DELETE FROM sessions WHERE id=? AND {allowed}", (session_id,))
    if not deleted.rowcount and await tx.fetch_one("SELECT 1 FROM sessions WHERE id=?", (session_id,)):
        raise ValueError("Session publication state does not permit this deletion")
    return history is not None and deleted.rowcount > 0


async def _change_revert(
    tx: Transaction, original: RevertState, assignment: str, values: tuple[Any, ...],
) -> tuple[int, str | None, int]:
    row = await tx.fetch_one(
        f"UPDATE sessions SET {assignment} WHERE {REVERT_MATCH} RETURNING archived,credential_id,configuration_version",
        (*values, *original.parameters()),
    )
    if row is None:
        raise RuntimeError(f"Fork {original.id} lost its original {original.fork_status} binding")
    return row[0], row[1], row[2]


class SessionsMixin(DatabaseBase):
    async def read_rewind_target(self, session_id: str, seq: int, *, preview: bool) -> dict[str, Any] | None:
        """Preview checks the target first. Rewind preserves whole-history error order."""
        async with self.transaction(write=False) as tx:
            if await has_duplicate_message_sequences(tx, session_id):
                raise DuplicateMessageSequences("duplicate_message_sequences")
            row = None
            if 0 <= seq < 2**63:
                row = await tx.fetch_one(
                    f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE session_id=? AND seq=?", (session_id, seq),
                )
                if row is not None and row[1] == "user":
                    try:
                        return (await _read_history_rows(tx, session_id, [row]))[0]
                    except RuntimeRecordError:
                        if preview:
                            raise

            # Missing, ineligible or damaged targets can hide an earlier
            # decoding failure. Let the original read decide in this snapshot.
            rows = await tx.fetch_all(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE session_id = ? ORDER BY seq", (session_id,),
            )
            messages = await _read_history_rows(tx, session_id, rows)
            return next((message for message in messages if message["seq"] == seq), None) if row is not None else None

    async def read_message_detail(
        self, session_id: str, user_id: str | None, seq: int, *, tool_context: SavedToolContext | None = None,
        include_terminal_identity: bool = False,
    ) -> MessageContent:
        """Authorize and resolve the original sequence within one read snapshot."""
        async with self.transaction(write=False) as tx:
            if await tx.fetch_one(
                f"SELECT id FROM sessions WHERE id=? AND user_id IS ? AND {published_session()}", (session_id, user_id),
            ) is None:
                raise MessageExportError("not_found")
            cursor = await tx.execute(
                f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE session_id=? AND seq=? LIMIT 2", (session_id, seq),
            )
            rows = await cursor.fetchall()
            if not rows:
                raise MessageExportError("not_found")
            if len(rows) != 1:
                raise MessageExportError("duplicate_message_sequences")
            return history_message((await _read_history_rows(tx, session_id, list(rows), tool_context=tool_context,
                                                            include_terminal_identity=include_terminal_identity))[0])

    async def get_request_missing_decisions(self, session_id: str, request_id: str) -> list[str]:
        """Original question resolutions, without inventing a new request outcome."""
        async with self.transaction(write=False) as tx:
            rows = await tx.fetch_all(
                "SELECT content FROM messages WHERE session_id=? AND type='question_closed' "
                "AND json_extract(tool_input,'$.reason')='needs_input' "
                "AND json_extract(tool_input,'$.question_resolution.request_id')=? ORDER BY seq",
                (session_id, request_id),
            )
            return [json.loads(row[0]) for row in rows]

    async def get_question_result(self, session_id: str, question_id: str) -> dict[str, Any] | None:
        """Read only the original question's committed resolution, including after retirement."""
        async with self.transaction(write=False) as tx:
            row = await tx.fetch_one(
                "SELECT content,tool_input FROM messages WHERE session_id=? AND tool_use_id=? "
                "AND type IN ('question_answer','question_closed') ORDER BY seq DESC LIMIT 1",
                (session_id, question_id),
            )
            if row is None:
                return None
            details = json.loads(row[1]) if row[1] else {}
            resolution = details.get("question_resolution")
            if not isinstance(resolution, dict) or resolution.get("question_id") != question_id:
                raise ValueError("Question has no structured resolution")
            return {"answer": json.loads(row[0]), "resolution": resolution, "reason": details.get("reason")}


    async def session_has_inputs(self, session_id: str) -> bool:
        """An empty builder has neither retained messages nor admitted inputs."""
        return bool(await self.sessions_with_inputs(session_id=session_id))

    async def sessions_with_inputs(
        self, user_id: str | None = None, *, session_id: str | None = None,
    ) -> set[str]:
        """Read admission and message presence together for a list or one conversation."""
        clauses = [_HAS_INPUTS]
        params = [HANDOFF_ADMISSION_CLOSED]
        if session_id is not None:
            clauses.append("s.id = ?")
            params.append(session_id)
        else:
            clauses.append("s.archived = 0")
        if user_id is not None:
            clauses.append("s.user_id = ?")
            params.append(user_id)
        async with self.transaction(write=False) as tx:
            rows = await tx.fetch_all("SELECT s.id FROM sessions s WHERE " + " AND ".join(clauses), params)
            return {row[0] for row in rows}

    async def read_native_details(
        self, session_id: str, user_id: str | None, anchor_seq: int,
        *, after_seq: int | None = None, limit: int = 50, tool_context: SavedToolContext | None = None,
        audit_through_seq: int | None = None,
    ) -> NativeDetailPage:
        from .native_details import read_native_details

        async with self.transaction(write=False) as tx:
            return await read_native_details(tx, session_id, user_id, anchor_seq, after_seq=after_seq,
                                             limit=limit, tool_context=tool_context, audit_through_seq=audit_through_seq)

    async def get_session_resume_id(self, session_id: str) -> str | None:
        """Read the committed history after the preceding writer has retired."""
        async with self.transaction(write=False) as tx:
            row = await tx.fetch_one("SELECT claude_session_id FROM sessions WHERE id=?", (session_id,))
            if row is None:
                raise ValueError("Session no longer exists")
            return row[0]

    async def read_resume_facts(
        self, session_id: str, *, proof: ResumeInputProof | None,
    ) -> ResumeAssessment:
        """Read committed history and any required input safety evidence in one snapshot."""
        if proof is None:
            return ResumeAssessment(await self.get_session_resume_id(session_id))
        async with self.transaction(write=False) as tx:
            row = await tx.fetch_one("SELECT claude_session_id FROM sessions WHERE id=?", (session_id,))
            if row is None:
                raise ValueError("Session no longer exists")
            native_id = row[0]
            if native_id is None:
                return ResumeAssessment(None)
            try:
                async with tx.optional_read(0.75) as expired:
                    return await _assess_resume_snapshot(tx, session_id, native_id, proof, expired)
            except OptionalReadBudgetExceeded:
                return ResumeAssessment(native_id, read_budget_exceeded=True, missing_evidence=("completed_audit",))

    async def get_session_binding(self, session_id: str) -> dict[str, Any] | None:
        """Relationship lookup for installed sessions; compare the exact owner."""
        async with self.transaction(write=False) as tx:
            cursor = await tx.execute(
                "SELECT id, agent_id, user_id, archived FROM sessions WHERE id = ? "
                f"AND {published_session()}",
                (session_id,),
            )
            row = await cursor.fetchone()
            if row is None:
                return None
            return {"id": row[0], "agent_id": row[1], "user_id": row[2], "archived": bool(row[3])}

    @asynccontextmanager
    async def session_relation_snapshot(
        self,
    ) -> AsyncIterator[Callable[[tuple[str, ...]], Awaitable[dict[str, SessionRelation]]]]:
        """Read exact session IDs in one snapshot, including archived rows.

        The caller compares exact owners. Hide foreign rows here and a CAS
        miss could mistake a changed binding for physical deletion.
        """
        async with self.transaction(write=False) as tx:
            async def read(session_ids: tuple[str, ...]) -> dict[str, SessionRelation]:
                placeholders = ", ".join("?" for _ in session_ids)
                rows = await tx.fetch_all(
                    "SELECT id, agent_id, user_id, origin, parent_session_id "
                    f"FROM sessions WHERE id IN ({placeholders})",
                    session_ids,
                )
                return {
                    session_id: SessionRelation(agent_id, user_id, origin or "user", parent_id)
                    for session_id, agent_id, user_id, origin, parent_id in rows
                }

            yield read

    async def load_delegation_states(self) -> list[dict[str, Any]]:
        """Load future round snapshots, including archived child conversations."""
        async with self.transaction(write=False) as tx:
            cursor = await tx.execute(
                "SELECT child.id, child.parent_session_id, child.user_id, "
                "child.agent_id, child.delegation_state " + _DELEGATION_RELATION +
                "AND child.delegation_state IS NOT NULL ORDER BY child.id"
            )
            return [
                {"id": row[0], "parent_session_id": row[1], "user_id": row[2],
                 "agent_id": row[3], "delegation_state": row[4]}
                for row in await cursor.fetchall()
            ]

    async def load_delegation_state(
        self, child_id: str, *, parent_session_id: str, user_id: str | None,
    ) -> str | None:
        """Load the round through its surviving owner and parent relationship."""
        async with self.transaction(write=False) as tx:
            cursor = await tx.execute(
                "SELECT child.delegation_state " + _DELEGATION_RELATION +
                "AND child.id = ? AND child.parent_session_id = ? "
                "AND child.user_id IS ?",
                (child_id, parent_session_id, user_id),
            )
            row = await cursor.fetchone()
            return row[0] if row else None

    async def compare_and_set_delegation_state(
        self, child_id: str, expected_json: str | None, new_json: str,
        *, parent_session_id: str, user_id: str | None, target_agent_id: str,
        parent_expected_state: str | None = None, parent_new_state: str | None = None,
        seal_request_id: str | None = None,
        review_binding: tuple[AdmittedRequest, str] | None = None,
        replace_round: bool = False,
    ) -> bool:
        """Commit a round only through its captured target and previous snapshot."""
        async with self.transaction(write=True) as tx:
            if review_binding is not None:
                caller, expected_ticket = review_binding
                stage = await ticket_review_stage(tx, caller)
                if stage is None:
                    raise TicketReviewAdmissionClosed("Formal review requires an active, confirmed ticket")
                if stage != expected_ticket:
                    raise TicketReviewAdmissionClosed("This formal review belongs to a different ticket; start a fresh review")
            if parent_expected_state is not None:
                parent = await tx.fetch_one("SELECT delegation_state FROM sessions WHERE id=? AND user_id IS ?",
                                            (parent_session_id, user_id))
                if parent is None or parent[0] != parent_expected_state:
                    return False
            if seal_request_id is not None:
                # The work owner explicitly requests a business seal. Ordinary
                # opaque snapshot CAS and already sealed metadata keep their
                # existing storage contract.
                current = await tx.fetch_one("SELECT child.id " + _DELEGATION_RELATION +
                    "AND child.id=? AND child.parent_session_id=? AND child.user_id IS ? "
                    "AND child.agent_id=? AND child.delegation_state IS ?",
                    (child_id, parent_session_id, user_id, target_agent_id, expected_json))
                if current is None:
                    return False
                proposed = json.loads(new_json)
                _, ready = await delegation_consumption(tx, child_id, proposed["work_id"],
                    set(proposed["child_work_ids"]), seal_request_id)
                if not ready:
                    raise DelegationWorkPending()
            cursor = await tx.execute(
                "UPDATE sessions SET delegation_state = ? WHERE id IN ("
                "SELECT child.id " + _DELEGATION_RELATION +
                "AND child.id = ? AND child.parent_session_id = ? "
                "AND child.user_id IS ? AND child.agent_id = ? "
                "AND child.delegation_state IS ?)",
                (new_json, child_id, parent_session_id, user_id, target_agent_id, expected_json),
            )
            saved = cursor.rowcount == 1
            if saved and replace_round and expected_json is not None:
                await preserve_superseded_delegation_conflicts(tx, parent_session_id, user_id, child_id, expected_json)
            if saved and parent_expected_state is not None:
                await tx.execute("UPDATE sessions SET delegation_state = ? WHERE id = ?", (parent_new_state, parent_session_id))
            return saved

    async def delegation_work_consumption(
        self, session_id: str, work_id: str, children: set[str], candidate: str,
    ) -> tuple[set[str], bool]:
        async with self.transaction(write=False) as tx:
            return await delegation_consumption(tx, session_id, work_id, children, candidate)

    async def save_session(
        self,
        session_id: str,
        name: str,
        working_dir: str,
        created_at: str,
        claude_session_id: str | None = None,
        credential_id: str | None = None,
        agent_id: str | None = None,
        origin: str = "user",
        backend: str = "claude-code",
        parent_session_id: str | None = None,
        delegation_request: str | None = None,
        user_id: str | None = None,
        app_id: str | None = None,
        *,
        defaults_source: str = "agent",
        model: str | None = None,
        reasoning_effort: str | None = None,
        service_tier: str | None = None,
        verify_configuration: ConfigurationGuard | None = None,
        fork_metadata: str | None = None,
        handoff_source: ConversationHandoffSource | None = None,
        archive_source: str | None = None,
    ) -> None:
        async with self.configuration_write(verify_configuration) as tx:
            if handoff_source is not None:
                from ..conversation_handoff import require_handoff_source

                await require_handoff_source(tx, handoff_source, user_id, working_dir)
            if app_id is not None:
                app = await tx.fetch_one("SELECT deletion FROM applications WHERE id=? AND user_id IS ?", (app_id, user_id))
                if app is not None and app[0] is not None:
                    raise ApplicationDeleting("Application deletion is unfinished")
            role = None
            if archive_source is not None and origin in {"fork", "delegation"} and app_id is not None:
                source = await tx.fetch_one(
                    "SELECT 1 FROM sessions WHERE id=? AND user_id IS ? AND archived=1 AND origin=? "
                    "AND working_dir=? AND " + published_session(),
                    (archive_source, user_id, origin, working_dir),
                )
                if not source:
                    raise ValueError("Archived application writer changed")
                role = await writer_role(tx, archive_source, app_id)
            await insert_session(tx, dict(
                id=session_id, name=name, working_dir=working_dir, created_at=created_at,
                claude_session_id=claude_session_id, credential_id=credential_id, agent_id=agent_id,
                origin=origin, backend=backend, parent_session_id=parent_session_id,
                delegation_request=delegation_request, app_id=app_id, user_id=user_id, app_role=role,
                defaults_source=defaults_source, model=model,
                reasoning_effort=reasoning_effort, service_tier=service_tier, fork_metadata=fork_metadata,
            ))
            if origin == "delegation" and parent_session_id:
                # Check the new account-scoped edge before commit. A deletion
                # that already captured the parent cannot admit another child.
                await require_application_writable(tx, session_id)

    async def install_session_history(
        self, record: dict[str, Any], rows: list[tuple[Any, ...]],
    ) -> None:
        """Commit a new session and its prepared transcript as one history write."""
        async with self.transaction(write=True) as tx:
            await insert_session(tx, record)
            if rows:
                async with install_new_session_relations(tx, record["id"]):
                    await tx.execute_many(_INSERT_MESSAGE, rows)

    def add_session_delete_hook(self, hook: Callable[[str], None]) -> None:
        """Notify a recording owner after this relationship is truly removed.

        Hooks are synchronous and perform no I/O. They close only recording
        responsibility; execution and resource retirement keep their owners.
        """
        if hook not in self._session_delete_hooks:
            self._session_delete_hooks.append(hook)

    async def check_session_deletion(self, session_id: str) -> None:
        async with self.transaction(write=False) as tx:
            await check_delegation_deletion(tx, session_id)

    async def delete_session(self, session_id: str, *, initializing_fork: bool = False) -> bool:
        """Only fork cleanup can retire a still-initializing row."""
        async with self.transaction(write=True) as tx:
            linked_schedule_history = await _delete_session_row(tx, session_id, initializing_fork=initializing_fork)
        for hook in tuple(self._session_delete_hooks):
            hook(session_id)
        return linked_schedule_history

    async def delete_session_and_unbind_applications(
        self,
        session_id: str,
        *,
        user_id: str,
        writers_retired: bool,
        unbind_specs: dict[str, ApplicationEntryCheck],
    ) -> tuple[bool, list[dict[str, Any]]]:
        """Atomically delete the session, unbind linked apps and converge legacy building rows."""
        key = (session_id, user_id)
        if key in self._pending_unbinds:
            return self._finish_unbinding(key)
        async with self.transaction(write=True) as tx:
            raw_bound = await tx.fetch_all(
                f"SELECT {self._APPLICATION_COLS} FROM applications WHERE session_id=?",
                (session_id,),
            )
            bound_rows = [self._row_to_application(row) for row in raw_bound]
            owned_ids: list[str] = []
            converge: list[ApplicationEntryCheck] = []
            for row in bound_rows:
                if row["user_id"] != user_id:
                    continue
                owned_ids.append(row["id"])
                if writers_retired and row["deletion"] is None and row["status"] == "building":
                    spec = unbind_specs.get(row["id"])
                    if spec is None or not spec.matches(row):
                        raise ApplicationEntryChanged()
                    converge.append(spec)
            linked_schedule_history = await _delete_session_row(tx, session_id)
            for spec in converge:
                await spec.apply(tx, unbound=True)
            unbound_rows: list[dict[str, Any]] = []
            if owned_ids:
                raw_after = await tx.fetch_all(
                    f"SELECT {self._APPLICATION_COLS} FROM applications "
                    "WHERE id IN (SELECT value FROM json_each(?)) AND user_id=?",
                    (json.dumps(owned_ids), user_id),
                )
                unbound_rows = [self._row_to_application(row) for row in raw_after]
                await _attach_latest_builds(tx, unbound_rows)
        # A retry after a synchronous hook failure cannot rediscover the old
        # binding. Keep the committed notification targets until hooks finish.
        self._pending_unbinds[key] = linked_schedule_history, unbound_rows
        return self._finish_unbinding(key)

    def _finish_unbinding(self, key: tuple[str, str]) -> tuple[bool, list[dict[str, Any]]]:
        for hook in tuple(self._session_delete_hooks):
            hook(key[0])
        return self._pending_unbinds.pop(key)

    async def snapshot_fork_messages(self, parent_id: str, after_seq: int) -> ForkMessageSnapshot:
        """Materialize the actual copy projection once for capacity validation."""
        async with self.transaction(write=False) as tx:
            snapshot = await _fork_message_snapshot(tx, parent_id, after_seq)
            binding = await tx.fetch_one("SELECT backend FROM sessions WHERE id=?", (parent_id,))
        if binding is not None:
            await asyncio.to_thread(snapshot.validate, binding[0])
        return snapshot

    async def read_acp_history_members(
        self, session_id: str, root: str, after_seq: int | None,
    ) -> dict[str, AcpHistoryMember] | None:
        """Read the original group and the member ledger under the same snapshot."""
        try:
            async with self.transaction(write=False) as tx, tx.optional_read(0.2) as expired:
                return await _read_acp_history_members(tx, session_id, root, after_seq, expired)
        except OptionalReadBudgetExceeded:
            return None

    async def retained_acp_history_roots(self, session_id: str, through_seq: int) -> list[str]:
        """Find carrier roots for actual original user messages retained at the cut."""
        try:
            async with self.transaction(write=False) as tx, tx.optional_read(0.2):
                return await retained_history_roots(tx, session_id, through_seq)
        except OptionalReadBudgetExceeded:
            return []

    async def session_input_history(self, session_id: str, request_id: str | None, *,
                                    check_replay: bool = True, stopped: PendingInputHistory | None = None,
                                    ) -> tuple[str | None, bool, str | None, RewindBinding | None]:
        """Read continuation and replay together before constructing another input."""
        async with self.transaction(write=False, lock_timeout=.25 if stopped or request_id is None else None) as tx:
            row = await tx.fetch_one("SELECT claude_session_id,fork_needs_replay,fork_metadata,rewind_device,"
                                     f"rewind_inode,app_device,app_inode,backend FROM sessions WHERE id=? AND {published_session()}",
                                     (session_id,))
            if row is None:
                raise ValueError("The input session no longer exists")
            (claude_session_id, fork_needs_replay, fork_metadata,
             rewind_device, rewind_inode, app_device, app_inode, session_backend) = row
            if stopped is not None:
                if request_id != stopped.request_id or session_backend != stopped.backend:
                    raise ValueError("The original input history binding changed")
                evidence = await tx.fetch_one(
                    "SELECT delivery_state,native_inputs FROM client_submissions "
                    "WHERE session_id=? AND request_id=? AND execution_owner=? AND execution_generation=?",
                    (session_id, request_id, stopped.request_id, stopped.generation))
                if evidence is None:
                    raise ValueError("The original input history binding changed")
                if stopped.replay_attempt is not None and not fork_needs_replay:
                    if (not claude_session_id or evidence[0] != "confirmed"
                            or stopped.backend in NATIVE_INPUT_BACKENDS.values() and not any(
                                item.kind == "start" and item.state == "accepted" and item.thread_id == claude_session_id
                                and item.attempt_id == stopped.replay_attempt and item.input_id == request_id
                                and NATIVE_INPUT_BACKENDS[item.transport] == stopped.backend
                                for item in map(decode_native_input, json.loads(evidence[1])))):
                        raise ValueError(f"History replay installation is unknown for original input {request_id}. "
                                         "Inspect it before continuing.")
            if fork_needs_replay and (check_replay or stopped is not None):
                # Only preparation excludes its own unsent request. Stop and
                # restored forks must check every opening, including the last.
                excluded = request_id if stopped is None else None
                uncertain = await tx.fetch_one(
                    "SELECT request_id FROM client_submissions WHERE session_id=? AND request_id IS NOT ? AND ("
                    "delivery_state<>'none' OR EXISTS(SELECT 1 FROM json_each(native_inputs) "
                    "WHERE json_extract(value,'$.state') NOT IN ('not_sent','rejected')) OR "
                    "execution_state IN ('running','unknown') AND json_array_length(native_inputs)=0) LIMIT 1",
                    (session_id, excluded))
                if uncertain:
                    raise ValueError(f"History replay installation is unknown for original input {uncertain[0]}; "
                                     "inspect that input and existing effects before continuing. Replay will not be sent again automatically.")
            return (claude_session_id, bool(fork_needs_replay), live_fork_metadata(fork_metadata),
                    RewindBinding.read(rewind_device, rewind_inode, app_device, app_inode))

    async def create_fork_session(
        self,
        *,
        fork_id: str,
        name: str,
        working_dir: str,
        created_at: str,
        parent_id: str,
        backend: str,
        model: str | None = None,
        reasoning_effort: str | None = None,
        service_tier: str | None = None,
        defaults_source: str = "agent",
        user_id: str | None = None,
        agent_id: str | None,
        credential_id: str | None,
        resume_id: str | None,
        fork_after_seq: int,
        fork_metadata: str | None = None,
        message_snapshot: ForkMessageSnapshot | None = None,
        inherit_application: bool = True,
        rewind_identity: tuple[int, int] | None = None,
        expected_app_id: str | None = None,
        app_role: str | None = None,
    ) -> str | None:
        """The DB-only half of the fork saga (session-rewind.md §5.1 step
        5): INSERT the fork `sessions` row (origin='fork',
        fork_status='initializing', optional native-copy resume hint) and copy the
        parent's messages with ``seq <= fork_after_seq`` — including input provenance,
        including their git anchors. For M=0 (`fork_after_seq == -1`) the SELECT
        matches nothing. `fork_metadata` is written at INSERT (not deferred) so a
        /fork duplicate's cleanup-credential pin survives a prepare failure
        (session-fork.md). No FS, no git, no shell here — a clean rollback
        unit: the two writes are wrapped so a failed message-copy rolls back the
        row insert rather than leaving an open transaction a later commit would
        flush (Vera review SHOULD-FIX #1)."""
        if message_snapshot is not None and (
                message_snapshot.parent_id != parent_id or message_snapshot.after_seq != fork_after_seq):
            raise ValueError("Fork message snapshot belongs to a different boundary")
        if message_snapshot is None:
            async with self.transaction(write=False) as tx:
                parent = await tx.fetch_one("SELECT user_id,backend FROM sessions WHERE id=?", (parent_id,))
                if parent is None or parent[0] != user_id:
                    raise ValueError("Session history ownership cannot cross accounts")
                message_snapshot = await _fork_message_snapshot(tx, parent_id, fork_after_seq)
            await asyncio.to_thread(message_snapshot.validate, parent[1])
        async with self.transaction(write=True) as tx:
            # Admission and ownership share the deletion phase's commit order.
            # A full copy reads the original files but owns independent resources.
            await require_application_writable(tx, parent_id)
            # A deleted App can leave historical ownership on the parent. Only
            # a currently registered writer can pass ownership to a new fork.
            owner = await writer_application(tx, parent_id) if inherit_application else None
            app_id = await retain_application_session_owner(tx, parent_id) if owner else None
            role = await writer_role(tx, parent_id, app_id) if app_id else None
            if app_id != expected_app_id or role != app_role:
                raise ValueError("Application binding changed during fork preparation")
            parent = await tx.fetch_one("SELECT user_id FROM sessions WHERE id=?", (parent_id,))
            if parent is None or parent[0] != user_id:
                raise ValueError("Session history ownership cannot cross accounts")
            await require_agent_not_deleting(tx, agent_id)
            if credential_id is not None:
                binding = await tx.fetch_one(
                    "SELECT id FROM backend_credentials WHERE id=? AND user_id IS ? AND backend=?",
                    (credential_id, user_id, backend),
                )
                credential_id = binding[0] if binding else None
            await tx.execute(
                "INSERT INTO sessions "
                "(id, name, working_dir, created_at, claude_session_id, "
                " credential_id, agent_id, origin, backend, model, user_id, "
                " forked_from_session_id, fork_after_seq, fork_needs_replay, "
                " fork_status, fork_metadata, reasoning_effort, service_tier, app_id, defaults_source, rewind_device, rewind_inode, app_role) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'fork', ?, ?, ?, ?, ?, 0, "
                " 'initializing', ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    fork_id, name, working_dir, created_at, resume_id,
                    credential_id, agent_id, backend, model, user_id, parent_id,
                    fork_after_seq, fork_metadata, reasoning_effort,
                    service_tier, app_id, defaults_source, *(rewind_identity or (None, None)), role,
                ),
            )
            async with install_new_session_relations(tx, fork_id, fork_claims=message_snapshot.relations):
                await tx.execute_many(
                    "INSERT INTO messages "
                    "(session_id, seq, role, type, content, tool_name, tool_input, "
                    " tool_use_id, is_error, session_id_ref, cost, attachments, "
                    " git_head, git_status_clean, created_at, runtime_metadata, git_ignored_baseline, terminal_request_id) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ((fork_id, *row) for row in message_snapshot.rows),
                )
        return app_id

    async def fork_ancestors(self, session_id: str) -> list[tuple[str, str | None]]:
        """Nearest ancestors and their owners in one snapshot, including dangling IDs."""
        async with self.transaction(write=False) as tx:
            rows = await tx.fetch_all("""
                WITH RECURSIVE ancestors(id, parent, owner) AS (
                    SELECT id, forked_from_session_id, user_id FROM sessions WHERE id=?
                    UNION
                    SELECT s.id, s.forked_from_session_id, s.user_id FROM ancestors a JOIN sessions s ON s.id=a.parent
                    WHERE a.parent!=''
                )
                SELECT id, parent, owner FROM ancestors
            """, (session_id,))
        links = {sid: (parent, owner) for sid, parent, owner in rows}
        ancestors = []
        seen: set[str] = set()
        while session_id in links and session_id not in seen:
            seen.add(session_id)
            parent = links[session_id][0]
            if not parent:
                break
            ancestors.append((parent, links.get(parent, (None, None))[1]))
            session_id = parent
        return ancestors

    async def fork_descendant_links(self, session_id: str) -> list[tuple[str, str]]:
        """Only the reachable edges, including archived and conflicting owners."""
        async with self.transaction(write=False) as tx:
            return await tx.fetch_all("""
                WITH RECURSIVE descendants(parent, id, position) AS (
                    SELECT forked_from_session_id, id, rowid FROM sessions
                    WHERE forked_from_session_id=? AND forked_from_session_id!=''
                    UNION
                    SELECT s.forked_from_session_id, s.id, s.rowid
                    FROM descendants d JOIN sessions s ON s.forked_from_session_id=d.id
                    WHERE d.id!=''
                )
                SELECT parent, id FROM descendants ORDER BY position
            """, (session_id,))

    async def load_sessions(
        self, *, include_archived: bool = False, user_id: str | None = None, session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Every session row, or only one account's (multi-tenancy.md §5).

        `user_id=None` is "no scoping asked for" — the boot-time load, which
        builds the whole in-memory map, and the recovery sweeps. Archived UI
        reads use load_archived_sessions; live ownership is filtered in memory.
        """
        async with self.transaction(write=False) as tx:
            query = f"SELECT {_SESSION_PROJECTION} FROM sessions s"
            clauses = [] if include_archived else ["archived = 0"]
            params: list[Any] = []
            if user_id is not None:
                clauses.append("user_id = ?")
                params.append(user_id)
            if session_id is not None:
                clauses.append("id = ?")
                params.append(session_id)
            if clauses:
                query += " WHERE " + " AND ".join(clauses)
            cursor = await tx.execute(query, params)
            rows = await cursor.fetchall()
            return [_decode_session(row) for row in rows]

    async def load_session_for_restore(
        self, session_id: str, user_id: str | None = None, target: RestoreTarget | None = None,
        settled: str | None = None,
    ) -> dict[str, Any] | None:
        """Read the session and its application admission from one snapshot."""
        guard = ""
        params: tuple[Any, ...] = ()
        if target is not None:
            match, values = target.match(allow_release=True)
            guard = f" AND {match} AND archived=0 AND fork_metadata=?"
            params = (*values, settled)
        async with self.transaction(write=False) as tx:
            row = await tx.fetch_one(
                f"SELECT {_SESSION_PROJECTION} FROM sessions s WHERE id=? AND (? IS NULL OR user_id=?) "
                f"AND {published_session()}{guard}",
                (session_id, user_id, user_id, *params),
            )
            if row is None:
                return None
            await require_application_writable(tx, session_id)
            return _decode_session(row)

    async def load_archived_sessions(
        self, *, user_id: str | None = None, session_id: str | None = None,
        unavailable_rewinds: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        """Owned archives and complete sequence state in one read snapshot.

        Optional ID restricts both session selection and message aggregation.
        None ownership retains the internal unscoped load_sessions convention.
        Rowid order preserves the list's original insertion order.
        """
        archive = "s.archived = 1"
        params: list[Any] = []
        if unavailable_rewinds:
            archive = f"({archive} OR (s.fork_status='ready' AND s.id IN (SELECT value FROM json_each(?))))"
            params.append(json.dumps(unavailable_rewinds))
        clauses = [archive, published_session()]
        if user_id is not None:
            clauses.append("s.user_id = ?")
            params.append(user_id)
        if session_id is not None:
            clauses.append("s.id = ?")
            params.append(session_id)
        async with self.transaction(write=False) as tx:
            rows = await tx.fetch_all(
                f"SELECT {_SESSION_PROJECTION}, COUNT(m.id), COALESCE(MAX(m.seq) + 1, 0), "
                f"COUNT(m.id) - COUNT(DISTINCT m.seq), {_HAS_ADMITTED_INPUT} FROM sessions s "
                "LEFT JOIN messages m ON m.session_id = s.id WHERE " + " AND ".join(clauses) +
                " GROUP BY s.rowid ORDER BY s.rowid", [HANDOFF_ADMISSION_CLOSED, *params],
            )
        return [{**_decode_session(row[:-4]), "message_count": row[-4],
                 "next_message_seq": row[-3], "duplicate_seqs": row[-2], "has_inputs": bool(row[-1])} for row in rows]

    async def get_archived_credential_id(self, session_id: str, user_id: str | None) -> str | None:
        """Read the exact owned archive's binding after any preceding deletion."""
        async with self.transaction(write=False) as tx:
            row = await tx.fetch_one(
                "SELECT credential_id FROM sessions WHERE id = ? AND user_id IS ? AND archived = 1 "
                f"AND {published_session()}",
                (session_id, user_id),
            )
            if row is None:
                raise ValueError("Archived conversation is no longer available")
            return row[0]

    async def get_archived_working_dir(self, session_id: str, user_id: str | None) -> str | None:
        """File reads need only the exact owned archive's directory binding."""
        async with self.transaction(write=False) as tx:
            row = await tx.fetch_one(
                "SELECT working_dir FROM sessions WHERE id = ? AND user_id IS ? AND archived = 1 "
                f"AND {published_session()}",
                (session_id, user_id),
            )
        return row[0] if row is not None else None

    async def count_messages(self, session_id: str) -> int:
        async with self.transaction(write=False) as tx:
            return await self._count(tx,
                "SELECT COUNT(*) FROM messages WHERE session_id = ?", (session_id,)
            )

    async def has_delivery_notice(self, session_id: str, delivery_id: str) -> bool:
        """A bounded lookup for one retained-result notice, not a task receipt."""
        async with self.transaction(write=False) as tx:
            cursor = await tx.execute(
                "SELECT 1 FROM messages WHERE session_id = ? AND role = 'system' "
                "AND type = 'delivery_notice' AND CASE WHEN json_valid(tool_input) THEN "
                "json_extract(tool_input, '$.delivery_id') = ? ELSE 0 END LIMIT 1",
                (session_id, delivery_id),
            )
            return await cursor.fetchone() is not None

    async def next_message_sequence(self, session_id: str) -> int:
        """Capture the history position of independent work without loading the conversation."""
        async with self.transaction(write=False) as tx:
            row = await tx.fetch_one("SELECT COALESCE(MAX(seq)+1,0) FROM messages WHERE session_id=?", (session_id,))
            assert row is not None
            return row[0]

    async def message_sequence_state(self, session_id: str) -> tuple[int, int, int]:
        """Row count, allocation floor and duplicate count are different facts."""
        async with self.transaction(write=False) as tx:
            cursor = await tx.execute(
                "SELECT COUNT(*), COALESCE(MAX(seq) + 1, 0), COUNT(*) - COUNT(DISTINCT seq) "
                "FROM messages WHERE session_id = ?", (session_id,),
            )
            row = await cursor.fetchone()
            assert row is not None
            return row[0], row[1], row[2]

    async def has_messages_before(self, session_id: str, seq: int | None) -> bool:
        async with self.transaction(write=False) as tx:
            if seq is None:
                return False
            cursor = await tx.execute(
                "SELECT 1 FROM messages WHERE session_id = ? AND seq < ? LIMIT 1", (session_id, seq),
            )
            return await cursor.fetchone() is not None

    async def raw_message_rows(self, session_id: str, user_id: str | None) -> AsyncIterator[bytes]:
        """A read-only export retaining storage ids and all duplicate sequences."""
        self.health.require_healthy()

        async def rows(reader: aiosqlite.Connection | Transaction) -> AsyncIterator[bytes]:
            cursor = await reader.execute(
                "SELECT m.* FROM messages m JOIN sessions s ON s.id = m.session_id "
                "WHERE m.session_id = ? AND s.user_id IS ? ORDER BY m.id", (session_id, user_id),
            )
            columns = [item[0] for item in cursor.description]
            try:
                while batch := await cursor.fetchmany(200):
                    for row in batch:
                        exported = history_diagnostics(dict(zip(columns, row, strict=True)), encoded=True)
                        yield (json.dumps(exported, ensure_ascii=False) + "\n").encode()
            finally:
                await cursor.close()

        if self._db_path == ":memory:":
            # A response consumer must never keep the shared transaction open.
            async with self.transaction(write=False) as tx:
                snapshot = [row async for row in rows(tx)]
            for row in snapshot:
                yield row
        else:
            uri = Path(self._db_path).resolve().as_uri() + "?mode=ro"
            async with aiosqlite.connect(uri, uri=True) as reader:
                async for row in rows(reader):
                    yield row

    async def append_message(
        self,
        session_id: str,
        seq: int,
        role: str,
        type: str,
        content: Any = None,
        tool_name: str | None = None,
        tool_input: dict[str, Any] | None = None,
        tool_use_id: str | None = None,
        is_error: bool | None = None,
        session_id_ref: str | None = None,
        cost: float | None = None,
        attachments: list[dict[str, Any]] | None = None,
        git_head: str | None = None,
        git_status_clean: bool | None = None,
        created_at: str | None = None,
        runtime_metadata: dict[str, Any] | None = None,
        terminal_request_id: str | None = None,
        git_ignored_baseline: str | None = None,
    ) -> None:
        async with self.transaction(write=True) as tx:
            return await self._append_message(tx, session_id, seq, role, type, content, tool_name, tool_input, tool_use_id, is_error, session_id_ref, cost, attachments, git_head, git_status_clean, created_at, runtime_metadata, terminal_request_id, git_ignored_baseline)

    async def _append_message(
        self, tx: Transaction,
        session_id: str,
        seq: int,
        role: str,
        type: str,
        content: Any = None,
        tool_name: str | None = None,
        tool_input: dict[str, Any] | None = None,
        tool_use_id: str | None = None,
        is_error: bool | None = None,
        session_id_ref: str | None = None,
        cost: float | None = None,
        attachments: list[dict[str, Any]] | None = None,
        git_head: str | None = None,
        git_status_clean: bool | None = None,
        created_at: str | None = None,
        runtime_metadata: dict[str, Any] | None = None,
        terminal_request_id: str | None = None,
        git_ignored_baseline: str | None = None,
    ) -> None:
        await tx.execute(_INSERT_MESSAGE, _message_values(
            session_id, seq, role, type, content=content, tool_name=tool_name, tool_input=tool_input,
            tool_use_id=tool_use_id, is_error=is_error, session_id_ref=session_id_ref, cost=cost,
            attachments=attachments, git_head=git_head, git_status_clean=git_status_clean,
            created_at=created_at, runtime_metadata=runtime_metadata, terminal_request_id=terminal_request_id,
            git_ignored_baseline=git_ignored_baseline,
        ))

    async def record_request(self, *, request_id: str, **message: Any) -> None:
        """Confirm one input and its server-owned context before execution.

        The message sequence and request identity are both fixed on retry.
        Context is compared as data here, never interpreted as authority.
        """
        async with self.transaction(write=True) as tx:
            tool_input = message.get("tool_input")
            context = tool_input.get("request_context") if isinstance(tool_input, dict) else None
            if (
                not request_id or not isinstance(context, dict)
                or context.get("request_id") != request_id
                or not isinstance(context.get("knowledge"), dict)
            ):
                raise ValueError("request context identity is missing or inconsistent")

            columns = (
                "session_id", "seq", "role", "type", "content", "tool_name",
                "tool_input", "tool_use_id", "is_error", "session_id_ref", "cost",
                "attachments", "git_head", "git_status_clean", "created_at",
                "runtime_metadata", "terminal_request_id", "git_ignored_baseline",
            )
            # Only an exact sequence can be an idempotent retry. Even then,
            # another input in this session must not claim the same identity.
            cols = ", ".join(columns)
            row = await tx.fetch_one(
                f"SELECT {cols} FROM messages WHERE session_id = ? AND seq = ?",
                (message["session_id"], message["seq"]),
            )
            # Unescaped JSON strings contain the literal ID. Keep the full
            # comparison for escapes and imported non-string identities:
            # json_extract can render arrays and objects as compact text.
            simple_id = isinstance(request_id, str) and request_id.isascii() and not request_id.startswith(("[", "{"))
            duplicate = await tx.fetch_one(
                "SELECT 1 FROM messages WHERE session_id = ? AND seq != ? "
                "AND role = 'user' AND type = 'text' AND tool_input IS NOT NULL "
                "AND (? OR instr(tool_input, ?) OR instr(tool_input, char(92)) OR typeof(tool_input) != 'text') "
                "AND CASE WHEN json_valid(tool_input) THEN json_extract(tool_input, '$.request_context.request_id') = ? END "
                "LIMIT 1",
                (message["session_id"], message["seq"], not simple_id, request_id, request_id),
            )
            if duplicate is not None:
                raise ValueError("request record conflict")
            message = dict(message)
            if not message.get("created_at"):
                message["created_at"] = row[14] if row is not None else datetime.now(UTC).isoformat()

            json_columns = {"content", "tool_input", "attachments", "runtime_metadata"}

            def canonical(value: Any) -> str | None:
                return json.dumps(value, sort_keys=True, separators=(",", ":")) if value is not None else None

            expected = []
            for column in columns:
                value = message.get(column)
                if column == "attachments" and not value:
                    value = None
                if column in json_columns:
                    value = canonical(value)
                elif column in {"is_error", "git_status_clean"} and value is not None:
                    value = int(value)
                expected.append(value)

            def matches(row: Any) -> bool:
                return all(
                    (canonical(json.loads(value)) if column in json_columns and value is not None else value) == wanted
                    for column, value, wanted in zip(columns, row, expected, strict=True)
                )

            if row is not None:
                if not matches(row):
                    raise ValueError("request record conflict")
            else:
                if context.get("source") == "handoff":
                    await self._begin_handoff_history(tx, message["session_id"], request_id)
                if context.get("source") == "handoff" or context.get("batch_return") is True:
                    await self._record_batch_input_context(tx, message["session_id"], request_id, context)
                await self._append_message(tx, **message)

    @staticmethod
    async def _begin_handoff_history(tx: Transaction, session_id: str, request_id: str) -> None:
        """The first input and its replay boundary become visible with the native detach."""
        row = await tx.fetch_one(
            "SELECT json_extract(payload,'$.previous_native_id'),json_extract(payload,'$.handoff_backend'),"
            "json_extract(payload,'$.handoff_intent.state'),json_extract(payload,'$.handoff_intent.batch_id') "
            "FROM client_submissions WHERE session_id=? AND request_id=? AND execution_state='running' "
            "AND execution_owner=request_id AND json_extract(payload,'$.source')='handoff'", (session_id, request_id))
        if row is None or not row[0]:
            raise ValueError("The handoff has no original native binding")
        if row[2] is not None:
            batch = await tx.fetch_one(
                "SELECT s.user_id FROM client_submissions JOIN sessions s ON s.id=client_submissions.session_id "
                "WHERE client_submissions.session_id=? AND request_id=? "
                f"AND json_extract(payload,'$.ticket_batch')='registered' AND {_BATCH_NOT_REPLACED}", (session_id, row[3]),
            )
            if row[2] != "validated" or batch is None or not await owner_is_available(tx, batch[0]):
                raise TicketHandoffActivationClosed("The original ticket authorization changed before handoff")
            await tx.execute("UPDATE client_submissions SET payload=json_set(payload,'$.handoff_intent.state','activated') "
                             "WHERE session_id=? AND request_id=?", (session_id, request_id))
        updated = await tx.execute("UPDATE sessions SET claude_session_id=NULL,context_state=NULL "
                                   "WHERE id=? AND claude_session_id=? AND backend=? AND fork_needs_replay=0",
                                   (session_id, row[0], row[1]))
        if updated.rowcount != 1:
            raise ValueError("The original native history changed before handoff")

    @staticmethod
    async def _record_batch_input_context(tx: Transaction, session_id: str, request_id: str, context: dict) -> None:
        from ..knowledge import decode_context

        encoded = json.dumps(context["knowledge"], ensure_ascii=False)
        knowledge = decode_context(encoded)
        if knowledge is None:
            raise ValueError("The ticket batch input has no verified execution context")
        updated = await tx.execute(
            "UPDATE client_submissions SET payload=json_set(payload,'$.knowledge',?,'$.trusted_request',?) "
            "WHERE session_id=? AND request_id=? AND execution_state='running' AND execution_owner=request_id "
            "AND (json_extract(payload,'$.source')='handoff' OR json_extract(payload,'$.batch_return')=1)",
            (encoded, knowledge.trusted_request, session_id, request_id))
        if updated.rowcount != 1:
            raise ValueError("The ticket batch input has no original execution binding")

    async def request_in_model_history(self, session_id: str, request_id: str, captured_after_seq: int | None) -> bool:
        """A detached task retains its source record across its caller's history boundary."""
        async with self.transaction(write=False) as tx:
            if captured_after_seq is not None:
                later = await tx.fetch_one(f"SELECT 1 FROM messages WHERE session_id=? AND seq>? AND {_HANDOFF_INPUT} LIMIT 1",
                                           (session_id, captured_after_seq))
                return later is None
            boundary = await tx.fetch_one(f"SELECT MAX(seq) FROM messages WHERE session_id=? AND {_HANDOFF_INPUT}", (session_id,))
            if boundary is None or boundary[0] is None:
                return True
            original = await tx.fetch_one(
                "SELECT seq FROM messages WHERE session_id=? AND role='user' AND type='text' AND "
                "CASE WHEN json_valid(tool_input) THEN json_extract(tool_input,'$.request_context.request_id')=? ELSE 0 END",
                (session_id, request_id))
            return original is not None and original[0] >= boundary[0]

    async def record_terminal(self, *, request_id: str, restore_unsent_handoff: bool = False,
                              schedule_stop_reason: str | None = None,
                              conversation_opening: bool = False,
                              conversation_opening_withdrawal: str | None = None,
                              conversation_opening_unsent: bool = False,
                              attempt_id: str | None = None, execution_generation: str | None = None,
                              answer_promotions: dict[int, dict[str, Any]] | None = None,
                              **message: Any) -> TerminalCommit:
        """Record one chosen outcome under its unique request identity."""
        async with self.transaction(write=True) as tx:
            session_id = message["session_id"]
            restored_history = None
            cursor = await tx.execute(
                f"SELECT {FACT_COLUMNS},m.cost,s.backend,m.created_at,m.is_error,m.session_id_ref "
                "FROM messages m JOIN sessions s ON s.id=m.session_id "
                "WHERE m.session_id = ? AND m.terminal_request_id = ?",
                (session_id, request_id),
            )
            row = await cursor.fetchone()
            content = message.get("content")
            promotions = answer_promotions or {}
            promoted_seqs: tuple[int, ...] = ()
            raw_answer = content.get("final_answer") if isinstance(content, dict) else None
            if isinstance(raw_answer, dict) and "version" in raw_answer:
                answer = VersionedFinalAnswerRef.model_validate(raw_answer)
                if answer.source.kind in {"claude", "acp"}:
                    # These drivers publish their bodies as progress until
                    # the original terminal certifies the complete group.
                    promoted_seqs = tuple(answer.message_seqs)
            if set(promotions) != set(promoted_seqs):
                raise TerminalConflict(row, request_id)
            if any(original.get("record", {}).get("text_purpose") != "progress" for original in promotions.values()):
                raise TerminalConflict(row, request_id)
            try:
                instruction = await cast(ClientSubmissionsMixin, self).settle_ticket_instruction(
                    tx, session_id, request_id, status=content.get("status") if isinstance(content, dict) else None,
                    attempt_id=attempt_id, generation=execution_generation, committed=row is not None,
                )
            except TicketInstructionConflict as error:
                raise TerminalConflict(row, request_id) from error
            if instruction is not None and instruction.supplement is not None:
                status = instruction.supplement.status
                if not isinstance(content, dict) or content.get("ticket_supplement") not in (None, status):
                    raise TerminalConflict(row, request_id)
                content = message["content"] = {**content, "ticket_supplement": status}
                message["tool_input"] = {
                    **(message.get("tool_input") or {}),
                    "ticket_supplement_receipt": instruction.supplement.model_dump(),
                }
            elif isinstance(content, dict) and content.get("ticket_supplement") is not None:
                raise TerminalConflict(row, request_id)
            expected = (
                message["seq"], message["role"], message["type"],
                message.get("content"), message["created_at"],
                message.get("is_error"), message.get("session_id_ref"), message.get("cost"), message.get("tool_input"),
                message.get("runtime_metadata"),
            )
            def matches(record: Any) -> bool:
                seq, role, kind, raw, metadata, inputs, _, cost, _, created, error_flag, ref = record
                actual = (seq, role, kind, json.loads(raw) if raw else None, created,
                          bool(error_flag) if error_flag is not None else None, ref, cost,
                          json.loads(inputs) if inputs else None, json.loads(metadata) if metadata else None)
                return actual == expected
            if row is not None:
                if not matches(row):
                    raise TerminalConflict(row, request_id)
            else:
                if restore_unsent_handoff:
                    reason = message["content"].get("code") or "withdrawn"
                    restored_history = await _withdraw_unsent_handoff(tx, session_id, request_id, reason)
                try:
                    await self._append_message(tx, **message, terminal_request_id=request_id)
                except aiosqlite.IntegrityError as error:
                    raise TerminalInsertRejected(*error.args) from error
                for seq, original in promotions.items():
                    promoted = await tx.execute(
                        "UPDATE messages SET runtime_metadata=json_set(runtime_metadata, '$.record.text_purpose', 'final_answer') "
                        "WHERE session_id=? AND seq=? AND role='assistant' AND type='text' AND runtime_metadata=?",
                        (session_id, seq, json.dumps(original)),
                    )
                    if promoted.rowcount != 1:
                        raise TerminalConflict(row, request_id)
            if promoted_seqs:
                # Verify the prefix from the same transaction that owns the
                # acknowledgment, including on a retry after the commit.
                backend = await tx.fetch_one("SELECT backend FROM sessions WHERE id=?", (session_id,))
                assert backend is not None
                try:
                    selected = inspect_runtime_terminal({**message, "terminal_request_id": request_id}, backend[0])
                    bodies = [runtime_fact_row(raw) for raw in await tx.fetch_all(*answer_bodies_query(session_id, promoted_seqs))]
                    answer_fragments(selected.fact, bodies)
                except RuntimeRecordError:
                    raise TerminalConflict(row, request_id) from None
                if row is not None:
                    for body in bodies:
                        metadata = body["runtime_metadata"]
                        original = promotions[body["seq"]]
                        if {**metadata, "record": {**metadata["record"], "text_purpose": "progress"}} != original:
                            raise TerminalConflict(row, request_id)
            # This request's ordinary input and terminal are one committed
            # fact. Notification and resource retirement cannot split them.
            if conversation_opening_unsent:
                # The local writer refused before its first frame, after the
                # send intent committed. Settle that intent with its outcome.
                await tx.execute(
                    "UPDATE client_submissions SET delivery_state='none' WHERE session_id=? AND request_id=? "
                    "AND execution_generation=? AND execution_owner=request_id AND execution_state='running' "
                    "AND delivery_state='unknown' AND reason_code='input_history_unconfirmed' "
                    "AND json_type(payload,'$.handoff_source')='object' "
                    "AND json_array_length(native_inputs)=0",
                    (session_id, request_id, execution_generation),
                )
            schedule_unsent = ("delivery_state='none' AND json_array_length(native_inputs)>0 "
                               "AND json_extract(payload,'$.source')='schedule'")
            settled_input = await tx.fetch_one(
                "UPDATE client_submissions SET execution_state=CASE WHEN delivery_state='unknown' THEN 'unknown' "
                "WHEN delivery_state='none' AND (json_array_length(native_inputs)>0 OR ? IS NOT NULL) "
                "THEN 'withdrawn' ELSE 'done' END,execution_owner=?,"
                f"withdrawn_at=CASE WHEN {schedule_unsent} THEN ? ELSE withdrawn_at END,"
                "reason_code=CASE WHEN delivery_state='unknown' THEN reason_code "
                f"WHEN {schedule_unsent} THEN ? ELSE ? END,"
                "state_version=state_version+1,updated_at=? "
                "WHERE session_id=? AND request_id=? AND execution_state IN ('pending','running') "
                "AND (execution_owner IS NULL OR execution_owner=?) "
                "RETURNING execution_state='withdrawn' AND withdrawn_at IS NOT NULL",
                (conversation_opening_withdrawal, request_id, message["created_at"], schedule_stop_reason,
                 conversation_opening_withdrawal, message["created_at"], session_id, request_id, request_id),
            )
            opening_confirmed = conversation_opening and await consume_confirmed_conversation_openings(tx, session_id, request_id)
            await tx.execute(
                f"UPDATE client_submissions AS i SET execution_state={ACP_INLINE_TERMINAL_STATE},"
                "reason_code=CASE WHEN delivery_state='unknown' THEN reason_code ELSE NULL END,"
                "state_version=state_version+1,updated_at=? WHERE session_id=? AND execution_owner=? "
                f"AND execution_state IN ('running','unknown') AND {ACP_INLINE_STEER} "
                f"AND execution_state!={ACP_INLINE_TERMINAL_STATE}",
                (message["created_at"], session_id, request_id),
            )
            return TerminalCommit(restored_history, content, instruction.batch_id if instruction is not None else None,
                                  promoted_seqs, schedule_withdrawn=bool(settled_input and settled_input[0]),
                                  conversation_opening_confirmed=opening_confirmed)

    async def get_session_owner(self, session_id: str) -> str | None:
        """Resolve an event's owner even after its session leaves the live map."""
        async with self.transaction(write=False) as tx:
            cursor = await tx.execute("SELECT user_id FROM sessions WHERE id = ?", (session_id,))
            row = await cursor.fetchone()
            return row[0] if row else None

    async def get_committed_terminal(
        self, session_id: str, request_id: str, *, lock_timeout: float | None = None,
    ) -> dict[str, Any] | None:
        saved = await self.get_terminal_record(session_id, request_id, lock_timeout=lock_timeout)
        return saved.outcome if saved is not None else None

    async def get_terminal_record(
        self, session_id: str, request_id: str, *, lock_timeout: float | None = None,
    ) -> SavedTerminal | None:
        """Read the outcome after earlier operations have committed or rolled back."""
        async with self.transaction(write=False, lock_timeout=lock_timeout) as tx:
            row = await tx.fetch_one(
                f"SELECT {FACT_COLUMNS},m.cost,s.backend,m.created_at FROM messages m JOIN sessions s ON s.id=m.session_id "
                "WHERE m.session_id=? AND m.terminal_request_id=? AND m.type='result'",
                (session_id, request_id),
            )
        if row is None:
            return None
        return await asyncio.to_thread(SavedTerminal.from_row, row)

    async def load_committed_request_messages(self, session_id: str, request_id: str) -> list[dict[str, Any]]:
        """Read one request's outcome and text in one committed snapshot."""
        async with self.transaction(write=False) as tx:
            return await self._request_messages(tx, session_id, request_id)

    @classmethod
    async def _request_messages(cls, tx: Transaction, session_id: str, request_id: str) -> list[dict[str, Any]]:
        return [cls._decode_result_row(row) for row in await cls._request_message_rows(tx, session_id, request_id)]

    @staticmethod
    async def _request_message_rows(
        tx: Transaction, session_id: str, request_id: str, *, include_terminal: bool = True,
    ) -> list[Any]:
        terminal_scope = "terminal_request_id=? OR " if include_terminal else ""
        terminal_params = (request_id,) if include_terminal else ()
        return await tx.fetch_all(
            f"SELECT {FACT_COLUMNS},m.cost FROM messages m WHERE session_id=? AND "
            f"({terminal_scope}(role='assistant' AND type='text' "
            "AND (CASE WHEN json_valid(tool_input) THEN json_extract(tool_input,'$.attempt_context.request_id') END=? "
            "OR CASE WHEN json_valid(runtime_metadata) THEN json_extract(runtime_metadata,'$.request_id') END=?))) ORDER BY seq",
            (session_id, *terminal_params, request_id, request_id),
        )

    @staticmethod
    def _decode_result_row(row: Any, *, exact: bool = False) -> dict[str, Any]:
        seq, role, kind, content, metadata, inputs, terminal = row[:7]
        content, metadata, inputs = decode_message_runtime_fields(
            kind, content if exact else content or None, metadata, inputs if exact else inputs or None, terminal_request_id=terminal,
        )
        return {"seq": seq, "role": role, "type": kind, "content": content, "tool_input": inputs,
                "runtime_metadata": metadata, "terminal_request_id": terminal, "cost": row[7] if len(row) > 7 else None}

    @staticmethod
    async def _saved_result_head(
        tx: Transaction, session_id: str, input_request_id: str,
    ) -> SessionResult | _SavedResultHead:
        binding = await tx.fetch_one("SELECT backend FROM sessions WHERE id=?", (session_id,))
        if binding is None:
            return SessionResult(input_request_id, input_request_id, missing="session_missing")
        acp = binding[0] == BackendKind.antigravity_cli
        original = await tx.fetch_one(
            "SELECT execution_owner,delivery_state,"
            "CASE WHEN ? AND delivery_state='confirmed' AND execution_owner<>request_id "
            "THEN native_inputs END FROM client_submissions WHERE session_id=? AND request_id=?",
            (acp, session_id, input_request_id),
        )
        if original is None:
            copied = await tx.fetch_one(
                "SELECT json_extract(tool_input,'$.copied_input') FROM messages "
                "WHERE session_id=? AND role='user' AND type='text' "
                "AND CASE WHEN json_valid(tool_input) THEN json_extract(tool_input,'$.request_context.request_id')=? END "
                "ORDER BY CASE WHEN ? AND json_extract(tool_input,'$.copied_input.request_id')=? "
                "THEN 0 ELSE 1 END LIMIT 1",
                (session_id, input_request_id, acp, input_request_id),
            )
            if copied and copied[0] is not None:
                evidence = decode_copied_result_input(copied[0], input_request_id)
                if evidence is None:
                    return SessionResult(input_request_id, input_request_id, missing="input_unconfirmed")
                owner, delivery = evidence.get("execution_owner"), evidence["delivery_state"]
                native_inputs = (json.dumps(evidence.get("native_inputs"))
                                 if acp and owner not in (None, input_request_id)
                                 and delivery == "confirmed" else None)
                original = (owner, delivery, native_inputs)
        request_id = input_request_id
        delivery_unknown = False
        if original is not None:
            owner, delivery, native_inputs = original
            if owner not in (None, input_request_id):
                if not await can_follow_carrier(tx, session_id, input_request_id, owner, delivery,
                                                acp=acp, native_inputs=native_inputs):
                    return SessionResult(input_request_id, request_id, missing="input_unconfirmed")
            delivery_unknown = delivery == "unknown"
            request_id = owner or input_request_id
        raw = await tx.fetch_one(
            f"SELECT {FACT_COLUMNS},m.cost FROM messages m "
            "WHERE m.session_id=? AND m.terminal_request_id=? AND m.type='result'",
            (session_id, request_id),
        )
        if raw is None:
            return SessionResult(input_request_id, request_id,
                                 missing="input_unconfirmed" if delivery_unknown else "terminal_missing")
        return _SavedResultHead(binding[0], request_id, raw, delivery_unknown)

    @staticmethod
    def _decode_result_head(
        input_request_id: str, head: _SavedResultHead,
    ) -> SessionResult | VersionedTerminal:
        request_id = head.request_id
        try:
            terminal = read_saved_terminal(head.row, head.backend)
            if isinstance(terminal, VersionedTerminal):
                source = terminal.fact.record.source
                if acp_group_source(source) and input_request_id != request_id:
                    return SessionResult(input_request_id, request_id, missing="input_unconfirmed")
                if terminal.requires_acp_opening and terminal.acp_group_owner_session_id is None:
                    # Missing native coordinates invalidate the saved reference before owner matching.
                    if isinstance(source, AcpRecordSource) and (
                        source.connection_generation is None or source.input_group_id is None
                    ):
                        return SessionResult(input_request_id, request_id, missing="answer_reference_invalid")
                    return SessionResult(input_request_id, request_id, missing="input_unconfirmed")
                if not head.delivery_unknown or terminal.requires_acp_opening:
                    return terminal
            elif not head.delivery_unknown:
                return legacy_terminal_result(input_request_id, request_id, terminal)
            return SessionResult(input_request_id, request_id, missing="input_unconfirmed")
        except (ValueError, TypeError, RecursionError):
            return SessionResult(input_request_id, request_id, missing="answer_reference_invalid")

    async def read_session_result(self, session_id: str, input_request_id: str) -> SessionResult:
        """Decode outside SQLite, then prove the same terminal in the evidence snapshot."""
        async with self.transaction(write=False) as tx:
            head = await self._saved_result_head(tx, session_id, input_request_id)
        if isinstance(head, SessionResult):
            return head
        request_id, raw = head.request_id, head.row
        terminal = await asyncio.to_thread(self._decode_result_head, input_request_id, head)
        scoped_group = isinstance(terminal, VersionedTerminal) and terminal.needs_acp_input_check
        seqs: list[int] | None
        if isinstance(terminal, VersionedTerminal):
            answer = terminal.fact.answer
            seqs = answer.message_seqs if answer is not None else []
            if not seqs and not scoped_group:
                return committed_versioned_result(input_request_id, terminal, raw[7], ())
        else:
            if terminal.outcome is None or terminal.missing:
                return terminal
            legacy_answer = terminal.outcome.final_answer
            seqs = legacy_answer.message_seqs if isinstance(legacy_answer, FinalAnswerRef) else None
            if seqs == []:
                return project_legacy_result(terminal, raw[0], [])
        query = await asyncio.to_thread(answer_bodies_query, session_id, seqs) if seqs is not None else None
        async with self.transaction(write=False) as tx:
            current = await self._saved_result_head(tx, session_id, input_request_id)
            if current != head:
                if isinstance(current, SessionResult):
                    return current
                return SessionResult(input_request_id, request_id, missing="terminal_changed")
            rows = (await tx.fetch_all(*query) if query is not None
                    else await self._request_message_rows(tx, session_id, request_id, include_terminal=False))
            group_evidence = (await _read_acp_group_evidence(tx, session_id, [AcpGroupScope.from_terminal(terminal)])
                              if isinstance(terminal, VersionedTerminal) and scoped_group else None)
        if isinstance(terminal, VersionedTerminal):
            if group_evidence is not None:
                try:
                    evidence = await asyncio.to_thread(AcpGroupEvidence, *group_evidence)
                    issue = await asyncio.to_thread(acp_group_input_issue, terminal, session_id, evidence)
                except (ValueError, TypeError, KeyError, RecursionError):
                    issue = "opening"
                if issue == "opening":
                    return SessionResult(input_request_id, request_id, missing="input_unconfirmed")
                if issue is not None:
                    terminal = replace(terminal, invalid_reference=True)
            return await asyncio.to_thread(committed_versioned_result, input_request_id, terminal, raw[7], rows)
        return await asyncio.to_thread(self._project_saved_legacy, terminal, raw[0], rows, query is not None)

    @classmethod
    def _project_saved_legacy(cls, terminal: SessionResult, seq: int, rows: list[Any], exact: bool) -> SessionResult:
        try:
            messages = [cls._decode_result_row(row, exact=exact) for row in rows]
            return project_legacy_result(terminal, seq, messages)
        except (ValueError, TypeError, RecursionError):
            return replace(terminal, missing="answer_reference_invalid")

    async def load_messages(
        self,
        session_id: str,
        limit: int = 0,
        offset: int = 0,
        *,
        max_seq: int | None = None,
        newest_first: bool = False,
        include_terminal_identity: bool = False,
        tool_context: SavedToolContext | None = None,
        acp_invocations: set[int] | None = None,
        require_unique_sequences: bool = False,
        unavailable_replies: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Messages for a session, oldest first by default.

        `max_seq` bounds the range in SQL. Callers that wanted a prefix used to
        load the whole transcript and drop the tail in a list comprehension —
        on the largest session here that is 4,600 rows read to keep a handful
        (polish-2026-09.md §4 B3). `messages_unique_sequence(session_id, seq)`
        makes the bounded form a range scan.

        `newest_first` exists for windowing: taking the most recent N means
        ordering descending, limiting, and reversing — otherwise LIMIT would
        return the *oldest* N. The result is still returned oldest-first so no
        caller has to care which direction it was fetched in.
        """
        async with self.transaction(write=False) as tx:
            if require_unique_sequences and await has_duplicate_message_sequences(tx, session_id):
                raise MessageExportError("duplicate_message_sequences")
            query = f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE session_id = ?"
            params: list = [session_id]
            if max_seq is not None:
                query += " AND seq <= ?"
                params.append(max_seq)
            query += " ORDER BY seq DESC" if newest_first else " ORDER BY seq"
            if limit > 0:
                query += " LIMIT ? OFFSET ?"
                params.extend([limit, offset])
            cursor = await tx.execute(query, params)
            rows = list(await cursor.fetchall())
            if newest_first:
                rows.reverse()  # fetched newest-first for the LIMIT; hand back in order
            return await _read_history_rows(tx, session_id, rows, include_terminal_identity=include_terminal_identity,
                                            tool_context=tool_context, acp_invocations=acp_invocations,
                                            unavailable_replies=unavailable_replies)

    async def read_message_export(
        self, session_id: str, user_id: str | None, *,
        snapshot: MessageExportSnapshot | None = None, after_seq: int | None = None,
        limit: int = 200,
    ) -> MessageExportPage:
        """Recheck ownership and read one page without holding an HTTP lease."""
        if after_seq is not None and snapshot is None:
            raise MessageExportError("snapshot_required")
        async with self.transaction(write=False) as tx:
            binding = await tx.fetch_one(
                "SELECT backend, claude_session_id, working_dir FROM sessions WHERE id=? AND user_id IS ? "
                f"AND {published_session()}",
                (session_id, user_id),
            )
            if binding is None:
                raise MessageExportError("not_found")
            if snapshot is None:
                aggregate = await tx.fetch_one(
                    "SELECT COALESCE(MAX(id), 0), COUNT(*), MAX(seq), COUNT(DISTINCT seq) "
                    "FROM messages WHERE session_id=?", (session_id,),
                )
                assert aggregate is not None
                if aggregate[1] != aggregate[3]:
                    raise MessageExportError("duplicate_message_sequences")
                snapshot = MessageExportSnapshot(
                    session_id=session_id, user_id=user_id, through_id=aggregate[0],
                    expected_count=aggregate[1], max_seq=aggregate[2],
                    backend=BackendKind(binding[0] or "claude-code"), claude_session_id=binding[1], working_dir=binding[2],
                )
            elif snapshot.session_id != session_id or snapshot.user_id != user_id:
                raise MessageExportError("snapshot_mismatch")
            query = f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE session_id=? AND id<=?"
            parameters = [session_id, snapshot.through_id]
            if after_seq is not None:
                query += " AND seq>?"
                parameters.append(after_seq)
            rows = await tx.fetch_all(query + " ORDER BY seq, id LIMIT ?", (*parameters, limit + 1))
            facts = await _read_history_rows(
                tx, session_id, list(rows[:limit]), through_id=snapshot.through_id, include_terminal_identity=True)
            if supports_acp_history(snapshot.backend):
                projected = await _project_acp_history(tx, session_id, {
                    row["seq"]: row["tool_input"] for row in facts
                    if row["role"] == "user" and row["type"] == "text" and isinstance(row["tool_input"], dict)
                }, backend=snapshot.backend, through_id=snapshot.through_id)
                for row in facts:
                    if row["seq"] in projected:
                        row["tool_input"] = projected[row["seq"]]
            messages = [history_message(row) for row in facts]
            more = len(rows) > limit
            return MessageExportPage(
                snapshot=snapshot, messages=messages, has_more=more,
                next_after_seq=messages[-1].seq if more else None,
            )

    async def load_incomplete_forks(self) -> list[dict[str, Any]]:
        """Fork rows whose §5.1 saga didn't reach 'ready' — startup recovery
        dispatches on `fork_status` (session-rewind.md §5.6.7). The
        resume id rides in `claude_session_id` (the pre-minted handle stored in
        the saga's step-5 INSERT)."""
        async with self.transaction(write=False) as tx:
            cursor = await tx.execute(
                "SELECT id, forked_from_session_id, working_dir, backend, "
                "claude_session_id, fork_status, fork_revert_record, credential_id, "
                "agent_id, fork_metadata, user_id, fork_after_seq, defaults_source, app_id, app_role, rewind_device, "
                "rewind_inode, app_device, app_inode, revert_root, revert_installation, revert_invocation "
                "FROM sessions WHERE origin = 'fork' AND fork_status IN "
                "('initializing','reverting','retired','pending','refused')"
            )
            rows = await cursor.fetchall()
            return [
                {
                    "id": r[0],
                    "forked_from_session_id": r[1],
                    "working_dir": r[2],
                    "backend": r[3] or "claude-code",
                    "resume_id": r[4],
                    "fork_status": r[5],
                    "fork_revert_record": r[6],
                    "credential_id": r[7],
                    "agent_id": r[8],
                    "fork_metadata": r[9],
                    "user_id": r[10],
                    "fork_after_seq": r[11],
                    "defaults_source": r[12],
                    "app_id": r[13], "app_role": r[14],
                    "rewind_device": r[15], "rewind_inode": r[16],
                    "app_device": r[17], "app_inode": r[18],
                    "revert_root": r[19], "revert_installation": r[20], "revert_invocation": r[21],
                }
                for r in rows
            ]

    async def load_revert_worktrees(self) -> list[tuple[str, str | None, tuple[int, int] | None]]:
        """Retained worktree boundaries, including older candidates without a saved root."""
        async with self.transaction(write=False) as tx:
            rows = await tx.fetch_all(
                "SELECT working_dir,revert_root,rewind_device,rewind_inode "
                f"FROM sessions WHERE {_UNRETIRED_REVERT}",
            )
        return [
            (cwd, root if isinstance(root, str) else None,
             (device, inode) if type(device) is int and type(inode) is int else None)
            for cwd, root, device, inode in rows
        ]

    async def has_reverting_fork(self, session_ids: list[str]) -> bool:
        if not session_ids:
            return False
        async with self.transaction(write=False) as tx:
            row = await tx.fetch_one(HAS_REVERTING_FORK, (json.dumps(session_ids),))
        return row is not None

    async def archive_retired_builder(
        self, session_id: str, app_id: str, ended_inputs: tuple[str, ...], generation: str,
        *, check: ApplicationEntryCheck | None = None, archive_check: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        """Close only this failed Owner's unsettled inputs as its paused queue is retired."""
        guard = ConfigurationGuard(archive_check) if archive_check is not None else None
        async with self.configuration_write(guard) as tx:
            if archive_check is not None:
                archive_check()
            archived = await tx.fetch_one(
                "UPDATE sessions SET archived=1 WHERE id=? AND app_id=? AND archived=0 RETURNING user_id",
                (session_id, app_id),
            )
            if archived is None:
                raise ValueError("Build session changed before archival")
            retired = await tx.fetch_all(
                "WITH ended AS (SELECT value FROM json_each(:ids)) "
                "UPDATE client_submissions AS i SET execution_state='unknown',"
                "reason_code=COALESCE(reason_code,'session_owner_ended'),"
                "state_version=state_version+1,updated_at=:now "
                "WHERE session_id=:sid AND request_id IN (SELECT value FROM ended) "
                "AND ((execution_state='pending' AND execution_owner IS NULL) OR "
                "(execution_state='running' AND execution_owner IN (SELECT value FROM ended) "
                "AND execution_generation=:generation)) "
                "AND json_extract(receipt,'$.accepted')=1 "
                f"AND i.payload IS NOT NULL AND {_MESSAGE_INPUT} "
                f"AND NOT EXISTS (SELECT 1 FROM messages m WHERE {_INPUT_TERMINAL}) RETURNING request_id",
                {"sid": session_id, "ids": json.dumps(ended_inputs), "generation": generation,
                 "now": datetime.now(UTC).isoformat()},
            )

            if check is None or not retired:
                return None
            raw = await tx.fetch_one(
                f"SELECT {self._APPLICATION_COLS} FROM applications WHERE id=? AND user_id=? AND session_id=? "
                "AND deletion IS NULL AND status='building'", (app_id, archived[0], session_id),
            )
            if raw is None:
                return None
            row = self._row_to_application(raw)
            if not check.matches(row):
                raise ApplicationEntryChanged()
            _, latest = await _latest_independent_build_request(tx, session_id)
            if latest is None or latest.request_id not in {item[0] for item in retired}:
                return None
            if await _has_active_build_input(tx, session_id):
                return None
            await check.apply(tx, unbound=False)
            # The publisher rereads current state after lifecycle locks are released.
            return row

    async def update_session_field(
        self, session_id: str, *, require_current_directory: Callable[[], None] | None = None,
        configuration_precondition: tuple[str, int] | None = None,
        before_update: Callable[[], None] | None = None,
        verify_configuration: ConfigurationGuard | None = None, **fields: Any,
    ) -> int | None:
        async with self.configuration_write(verify_configuration) as tx:
            allowed = {
                "name",
                "working_dir",
                "claude_session_id",
                "credential_id",
                "archived",
                "agent_id",
                "origin",
                "backend",
                "defaults_source",
                "model",
                "reasoning_effort",
                "service_tier",
                "context_state",
                # Fork columns (session-rewind.md §4). fork_metadata is
                # nullable+clearable (set to None to clear after first turn);
                # the others are written across the §5.1 saga.
                "forked_from_session_id",
                "fork_after_seq",
                "fork_needs_replay",
                "fork_metadata",

            }
            # Columns that must be writable to NULL. `fork_metadata` clears after
            # the fork's first result; `claude_session_id` must be clearable when
            # full-copy preparation falls back to replay without native history.
            # Otherwise a restart would adopt its unused pre-minted resume hint.
            # Other columns omitted by the caller are
            # left untouched. Model, effort and credential overrides clear to
            # NULL to restore inheritance.
            nullable = {"fork_metadata", "claude_session_id", "model", "reasoning_effort", "credential_id", "service_tier", "context_state"}
            bool_fields = {"archived", "fork_needs_replay"}
            updates: dict[str, Any] = {}
            for k, v in fields.items():
                if k not in allowed:
                    continue
                if v is None and k not in nullable:
                    continue
                updates[k] = int(bool(v)) if k in bool_fields else v
            if not updates and configuration_precondition is None:
                return None
            await require_agent_not_deleting(tx, updates.get("agent_id"))
            assignments = [f"{k} = ?" for k in updates]
            values = [*updates.values(), session_id]
            if require_current_directory is not None:
                require_current_directory()
            version = None
            if before_update is not None:
                before_update()
            if configuration_precondition is None:
                await tx.execute(f"UPDATE sessions SET {', '.join(assignments)} WHERE id = ?", values)
            else:
                assignments.append("configuration_version = configuration_version + 1")
                row = await tx.fetch_one(
                    f"UPDATE sessions SET {', '.join(assignments)} "
                    "WHERE id = ? AND backend = ? AND configuration_version = ? RETURNING configuration_version",
                    [*values, *configuration_precondition],
                )
                if row is not None:
                    version = int(row[0])
            if require_current_directory is not None:
                require_current_directory()
        return version

    async def begin_bound_archive_restore(
        self, session_id: str, metadata: str | None, marker: str, *, target: RestoreTarget, was_archived: bool = True,
        require_current_directory: Callable[[], None],
    ) -> RestoreTarget | None:
        match, params = target.match()
        async with self.transaction(before_commit=require_current_directory) as tx:
            await require_application_writable(tx, session_id)
            require_current_directory()
            row = await tx.fetch_one(
                "UPDATE sessions SET archived=0, "
                "fork_metadata=json_set(COALESCE(fork_metadata, '{}'), '$.rewind_restore_pending', ?) "
                f"WHERE id=? AND archived=? AND fork_metadata IS ? AND {match} RETURNING id",
                (marker, session_id, int(was_archived), metadata, *params),
            )
            if row is None:
                return None
            # Only the application selected by delete_application can release this binding.
            app = await tx.fetch_one(
                "SELECT a.id FROM applications a JOIN sessions s ON a.user_id IS s.user_id "
                "WHERE s.id=? AND (a.id=s.app_id OR a.session_id=s.id)", (session_id,),
            )
            return replace(target, cleanup_app=app[0] if app else None)

    async def settle_bound_archive_restore(
        self, session_id: str, marker: str | bool, *, archived: bool, target: RestoreTarget,
        require_current_directory: Callable[[], None] | None = None,
    ) -> str | None:
        """Return metadata only if the original restore reached the requested archive state."""
        match, params = target.match(allow_release=True)
        async with self.transaction(before_commit=require_current_directory) as tx:
            if not archived:
                await require_application_writable(tx, session_id)
            if require_current_directory is not None:
                require_current_directory()
            # A deleted App can leave its parent Git root intact. Consume the
            # original marker on release, but never publish that failed restore.
            row = await tx.fetch_one(
                "UPDATE sessions SET archived=(? OR (? AND rewind_device IS NULL AND app_device IS NULL)), "
                "fork_metadata=json_remove(fork_metadata, '$.rewind_restore_pending') "
                f"WHERE id=? AND archived=0 AND {match} AND CASE WHEN json_valid(fork_metadata) "
                "THEN json_extract(fork_metadata, '$.rewind_restore_pending') END = ? RETURNING fork_metadata, archived",
                (int(archived), target.binding is not None, session_id, *params, marker),
            )
            return row[0] if row and bool(row[1]) == archived else None

    async def rearchive_confirmed_bound_restore(
        self, session_id: str, confirmed_metadata: str | None, target: RestoreTarget,
    ) -> bool:
        """Compensate a commit acknowledged before the live session was installed."""
        match, params = target.match()
        async with self.transaction(write=True) as tx:
            cursor = await tx.execute(
                f"UPDATE sessions SET archived=1 WHERE id=? AND archived=0 AND fork_metadata IS ? AND {match}",
                (session_id, confirmed_metadata, *params),
            )
            return cursor.rowcount == 1

    async def begin_fork_revert(
        self, original: RevertState, *, root: str, installation: str | None, invocation: str | None,
        app_identity: tuple[int, int] | None, require_current_directory: Callable[[], None],
    ) -> RevertState:
        if original.fork_status != "initializing":
            raise ValueError("Revert must start on the original initializing fork")
        device, inode = app_identity or (None, None)
        async with self.transaction(before_commit=require_current_directory) as tx:
            require_current_directory()
            await _change_revert(
                tx, original, "fork_status='reverting', revert_root=?, revert_installation=?, revert_invocation=?, "
                "app_device=?, app_inode=?", (root, installation, invocation, device, inode),
            )
        return replace(original, fork_status="reverting", revert_root=root, revert_installation=installation,
                       revert_invocation=invocation, app_device=device, app_inode=inode)

    async def observe_fork_revert(self, original: RevertState, observation: str) -> RevertState:
        if original.fork_status != "reverting" or original.fork_revert_record is not None:
            raise ValueError("A partial observation requires an unobserved writer")
        async with self.transaction() as tx:
            await _change_revert(tx, original, "fork_revert_record=?", (observation,))
        return replace(original, fork_revert_record=observation)

    async def finish_fork_revert(
        self, original: RevertState, record: str, *, require_current_directory: Callable[[], None],
    ) -> RevertState:
        """Persist the Git result and its compensation material before admission."""
        if original.fork_status not in {"reverting", "retired"}:
            raise ValueError("Fork has no outstanding revert")
        async with self.transaction(before_commit=require_current_directory) as tx:
            require_current_directory()
            await _change_revert(tx, original, "fork_revert_record=?, fork_status='pending', "
                                 "revert_installation=NULL, revert_invocation=NULL", (record,))
        return replace(original, fork_status="pending", fork_revert_record=record,
                       revert_installation=None, revert_invocation=None)

    async def admit_fork_revert(
        self, pending: RevertState, require_current_directory: Callable[[], None],
    ) -> RevertAdmission:
        if pending.fork_status != "pending":
            raise ValueError("Fork has no pending result")
        require_current_directory()
        async with self.transaction(write=False, before_commit=require_current_directory) as tx:
            if not await tx.fetch_one(f"SELECT 1 FROM sessions WHERE {REVERT_MATCH}", pending.parameters()):
                raise RuntimeError(f"Fork {pending.id} lost its pending revert")
        require_current_directory()
        return RevertAdmission(pending)

    async def publish_fork_revert(
        self, admission: RevertAdmission, metadata: str,
    ) -> tuple[bool, bool, str | None, int]:
        """Record the original decision. Capture mutable bindings at publication, including on retry."""
        pending = admission.pending
        if pending.fork_status != "pending":
            raise ValueError("Fork has no pending result")
        async with self.transaction() as tx:
            row = await _change_revert(tx, pending, "fork_metadata=?, fork_status='ready', revert_root=NULL", (metadata,))
            application_deleting = await application_deletion_blocks_session(tx, pending.id)
        return bool(row[0]), application_deleting, row[1], row[2]

    async def retain_fork_revert(self, original: RevertState, record: str) -> None:
        """Refuse only this uninstalled result. Never replace a pending decision's evidence."""
        if (original.fork_status not in {"reverting", "retired", "pending"}
                or original.fork_status == "pending" and original.fork_revert_record != record):
            raise ValueError("Fork has no matching revert to refuse")
        async with self.transaction() as tx:
            await _change_revert(tx, original, "fork_revert_record=?, fork_status='refused', "
                                 "revert_installation=NULL, revert_invocation=NULL", (record,))

    async def finish_rewind_fork(
        self, session_id: str, *, require_current_directory: Callable[[], None],
    ) -> tuple[str | None, int]:
        """Promote a rewind without file revert and capture its credential binding."""
        async with self.transaction(before_commit=require_current_directory) as tx:
            require_current_directory()
            row = await tx.fetch_one(
                "UPDATE sessions SET fork_status='ready' "
                "WHERE id=? AND origin='fork' AND fork_status='initializing' "
                "RETURNING credential_id, configuration_version", (session_id,),
            )
            if row is None:
                raise RuntimeError("Rewind lost its initializing row")
            return row[0], row[1]

    async def finish_full_copy_fork(
        self, session_id: str, resume_id: str | None, needs_replay: bool,
        require_current_directory: Callable[[], None],
    ) -> tuple[str | None, int]:
        """Commit prepared artifacts; a pending delivery still needs admission."""
        async with self.transaction(before_commit=require_current_directory) as tx:
            require_current_directory()
            updated = await tx.execute(
                """UPDATE sessions SET claude_session_id=?, fork_needs_replay=?, fork_status='ready'
                   WHERE id=? AND origin='fork' AND fork_status='initializing'""",
                (resume_id, int(needs_replay), session_id),
            )
            if updated.rowcount != 1:
                raise RuntimeError("Full-copy fork lost its initializing row")
            row = await tx.fetch_one(
                "SELECT credential_id, configuration_version FROM sessions WHERE id=?", (session_id,),
            )
            assert row is not None
            return row[0], row[1]

    async def retract_full_copy(self, session_id: str, metadata: str | None) -> None:
        """Restore cleanup responsibility only for the just-promoted, undelivered copy."""
        async with self.transaction() as tx:
            changed = await tx.execute(
                "UPDATE sessions SET fork_status='initializing' WHERE id=? AND origin='fork' AND fork_status='ready' "
                "AND fork_metadata=? AND json_type(fork_metadata,'$.copy_delivery_pending')='true'",
                (session_id, metadata),
            )
            if changed.rowcount != 1:
                raise RuntimeError("Full-copy fork lost its pending delivery")

    async def acknowledge_full_copy_delivery(self, session_id: str) -> None:
        """Retire the publication check without replacing input-owned metadata."""
        async with self.transaction() as tx:
            await tx.execute(
                """UPDATE sessions SET fork_metadata=json_remove(fork_metadata, '$.copy_delivery_pending')
                   WHERE id=? AND origin='fork' AND fork_status='ready'
                     AND CASE WHEN json_valid(fork_metadata)
                              THEN json_extract(fork_metadata, '$.copy_delivery_pending') END = 1""",
                (session_id,),
            )

    async def full_copy_has_admitted_input(self, session_id: str) -> bool:
        """A fork copies transcript rows; only this session's own inputs prove admission."""
        async with self.transaction(write=False) as tx:
            return await tx.fetch_one(
                "SELECT 1 FROM client_submissions WHERE session_id=? AND payload IS NOT NULL LIMIT 1",
                (session_id,),
            ) is not None

    async def count_active_sessions_for_agent(self, agent_id: str) -> int:
        async with self.transaction(write=False) as tx:
            return await self._count(tx,
                "SELECT COUNT(*) FROM sessions WHERE agent_id = ? AND archived = 0",
                (agent_id,),
            )

    async def count_sessions_for_agent(self, agent_id: str) -> int:
        async with self.transaction(write=False) as tx:
            return await self._count(tx,
                "SELECT COUNT(*) FROM sessions WHERE agent_id = ?",
                (agent_id,),
            )

    async def list_bg_tasks_for_session(
        self, session_id: str, *, limit: int = 200
    ) -> list[dict[str, Any]]:
        async with self.transaction(write=False) as tx:
            cursor = await tx.execute(
                f"SELECT {self._BG_TASK_COLS} FROM bg_tasks "
                "WHERE session_id = ? ORDER BY started_at DESC LIMIT ?",
                (session_id, limit),
            )
            rows = await cursor.fetchall()
            return [self._row_to_bg_task(r) for r in rows]
