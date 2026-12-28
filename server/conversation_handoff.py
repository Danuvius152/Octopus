"""Read saved conversation evidence for a same-directory opening."""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from pydantic import ValidationError

from .db.transaction import OptionalReadBudgetExceeded
from .execution_identity import process_group_exited
from .file_viewer import WorkingDirectoryUnavailable, open_session_working_directory
from .fork_helpers import recorded_handoff_evidence
from .models import ConversationHandoffDraft, RuntimeMetadata
from .runtime_record_reads import (
    FACT_COLUMNS,
    AcpGroupEvidence,
    AcpGroupScope,
    RuntimeRecordError,
    VersionedTerminal,
    _copied_result_input,
    _runtime_json,
    acp_group_input_issue,
    acp_group_source,
    inspect_legacy_turn_outcome,
    inspect_runtime_fact,
    inspect_runtime_terminal,
    requires_acp_opening,
    runtime_fact_row,
    validate_acp_resume_exit_terminal,
)
from .runtime_records import has_versioned_record
from .session_operations import ConversationHandoffSource
from .session_results import committed_versioned_result
from .submission_models import AcpNativeInputEvidence, decode_native_input
from .workspace import decode_extra_roots, paths_for

if TYPE_CHECKING:
    from .db.sessions import AcpHistoryReport
    from .db.transaction import Transaction
    from .sessions.base import Session, SessionManagerBase

_DRAFT_RECORDS = 64
_RECORD_BYTES = 16_384
_EVIDENCE_BYTES = 1024 * 1024
_GOAL_CHARS = 2400
_HANDOFF_READ_SECONDS = 0.12
# Keep the terminal hit even when the body is too large to verify.
_TERMINAL_BODY = (
    " LEFT JOIN messages m ON m.id=t.id AND coalesce(length(CAST(t.content AS BLOB)),0)"
    "+coalesce(length(CAST(t.tool_input AS BLOB)),0)+coalesce(length(CAST(t.runtime_metadata AS BLOB)),0)<=? "
)


class ConversationHandoffChanged(ValueError):
    code = "handoff_source_changed"

    def __init__(self) -> None:
        super().__init__("The original conversation changed. Review a fresh handoff draft before sending. Your edits were kept.")


class ConversationHandoffNotRetired(ValueError):
    code = "handoff_writer_unconfirmed"

    def __init__(self) -> None:
        super().__init__("The original writer has not confirmed retirement. Stop the original execution and wait, "
                         "or use an authorized isolated directory. Your edits were kept.")


class ConversationHandoffPending(ValueError):
    code = "handoff_opening_pending"

    def __init__(self) -> None:
        super().__init__("Check the first handoff submission before sending another message. Your edits were kept.")


class ConversationHandoffAuthorityChanged(ValueError):
    code = "handoff_authority_changed"

    def __init__(self) -> None:
        super().__init__("The working directory or model credential is no longer authorized. Your edits were kept.")


class ConversationHandoffReadIncomplete(ValueError):
    code = "handoff_read_budget_exceeded"

    def __init__(self) -> None:
        super().__init__("The source evidence could not be checked within the read budget. Your edits were kept.")


HANDOFF_REFUSALS = {
    ConversationHandoffChanged.code: ConversationHandoffChanged,
    ConversationHandoffNotRetired.code: ConversationHandoffNotRetired,
    ConversationHandoffAuthorityChanged.code: ConversationHandoffAuthorityChanged,
    ConversationHandoffReadIncomplete.code: ConversationHandoffReadIncomplete,
}


def conversation_handoff_source(metadata: str | None) -> ConversationHandoffSource | None:
    if metadata is None:
        return None
    try:
        value = json.loads(metadata)
    except (ValueError, RecursionError):
        return None  # Legacy fork metadata has no known handoff binding.
    if not isinstance(value, dict) or "handoff_source" not in value:
        return None
    try:
        return ConversationHandoffSource.model_validate(value["handoff_source"])
    except ValidationError as error:
        raise ConversationHandoffChanged() from error


@dataclass(frozen=True)
class SelectedMessage:
    row_id: int
    seq: int
    human_excerpt: str | None
    digest: str
    copied_input: dict[str, Any] | None


async def _selected_message(
    tx: Transaction, session_id: str, request_id: str, *, delivery: str | None, allow_absent: bool = False,
) -> tuple[SelectedMessage | None, bool]:
    """A request owns one saved message across retries. Copies have a separate origin."""
    rows = await tx.fetch_all(
        "SELECT id,seq FROM messages "
        "WHERE session_id=? AND role='user' AND type='text' AND CASE WHEN json_valid(tool_input) THEN "
        "(? OR json_type(tool_input,'$.copied_input') IS NULL) AND EXISTS ("
        "SELECT 1 FROM json_each(tool_input) c, json_each(CASE WHEN c.type='object' THEN c.value END) r "
        "WHERE c.key IN ('request_context','copied_input') AND r.key='request_id' AND r.value=?) END LIMIT 2",
        (session_id, delivery is None, request_id),
    )
    if not rows:
        # An admitted input may never have reached the message writer.
        return None, not allow_absent and delivery != "none"
    if len(rows) != 1:
        return None, True
    row_id, seq = rows[0]
    # SQL locates possible matches. Only the strict decoder can rule out
    # conflicting keys in the original bytes and bind this unique detail.
    bodies = await tx.fetch_all(
        "SELECT id,seq,role,type,CASE WHEN length(CAST(content AS BLOB))<=? THEN CAST(content AS BLOB) END,"
        "NULL,CASE WHEN length(CAST(tool_input AS BLOB))<=? THEN CAST(tool_input AS BLOB) END,NULL "
        "FROM messages WHERE session_id=? AND seq=? LIMIT 2", (_EVIDENCE_BYTES, _EVIDENCE_BYTES, session_id, seq),
    )
    if len(bodies) != 1 or bodies[0][0] != row_id:
        return None, True
    try:
        fact = runtime_fact_row(bodies[0][1:])
        text, fields = fact["content"], fact["tool_input"]
        context = fields.get("request_context") if isinstance(fields, dict) else None
        if not isinstance(context, dict) or context.get("request_id") != request_id or not isinstance(text, str):
            return None, True
        human = context.get("source") in (None, "human")
        if delivery is not None and not human:
            return None, True  # Conflicts with the selected human submission.
        text.encode()
    except (RuntimeRecordError, UnicodeError):
        return None, True
    digest = hashlib.sha256(bodies[0][4])
    copied = None
    if "copied_input" in fields:
        copied = _copied_result_input(fields["copied_input"], request_id)
        if (delivery is not None or copied is None or not isinstance(copied.get("source_session_id"), str)
                or copied["source_session_id"] in ("", session_id) or copied.get("execution_owner") == ""
                or copied.get("execution_state") not in ("pending", "running", "done", "withdrawn", "unknown")
                or not isinstance(copied.get("native_inputs"), list)):
            return None, True
        # Rebinding an old copied receipt must invalidate the reviewed source
        # even when the text and the most recent rows have not changed.
        digest.update(bodies[0][6])
    # A scheduled owner still has a receipt, even though it supplies no human goal.
    return SelectedMessage(row_id, seq, text[:_GOAL_CHARS + 1] if human else None, digest.hexdigest(), copied), False


async def _copied_carrier_matches(tx: Transaction, session_id: str, carrier: str, origin: str) -> bool:
    """A terminal may stand alone. Any retained owner must belong to this same copy."""
    if await tx.fetch_one("SELECT 1 FROM client_submissions WHERE session_id=? AND request_id=?", (session_id, carrier)):
        return False
    message, conflict = await _selected_message(tx, session_id, carrier, delivery=None, allow_absent=True)
    if conflict or message is None:
        return not conflict
    receipt = message.copied_input
    return (receipt is not None and receipt["source_session_id"] == origin
            and receipt.get("execution_owner") in (None, carrier) and receipt["execution_state"] == "done")


def _terminal_attempt(request: str, fields: Any) -> str | None:
    if not isinstance(fields, dict) or "attempt_context" not in fields:
        return None  # Legacy terminal without an attempt.
    context = fields["attempt_context"]
    if not isinstance(context, dict) or context.get("request_id") != request:
        raise RuntimeRecordError()
    if context.get("attempt_id") is None:
        return None  # Legacy contexts can carry only a request.
    if not isinstance(context["attempt_id"], str) or not context["attempt_id"]:
        raise RuntimeRecordError()
    return context["attempt_id"]


async def _draft_rows(
    tx: Transaction, session_id: str, through_seq: int, *, selected: list[int] | None = None,
) -> list[Any]:
    """Recheck selected bodies within the draft's original row and byte limits."""
    if selected is not None and (not selected or len(selected) > _DRAFT_RECORDS):
        return []
    selection = json.dumps(selected) if selected is not None else None
    return await tx.fetch_all(
        f"SELECT {FACT_COLUMNS},m.tool_name,m.tool_use_id,m.is_error FROM messages m "
        "WHERE m.session_id=? AND m.seq IN (SELECT seq FROM messages WHERE session_id=? AND seq<=? ORDER BY seq DESC LIMIT ?) "
        "AND (? IS NULL OR m.seq IN (SELECT value FROM json_each(?))) "
        "AND coalesce(length(CAST(m.content AS BLOB)),0)+coalesce(length(CAST(m.tool_input AS BLOB)),0)"
        "+coalesce(length(CAST(m.runtime_metadata AS BLOB)),0)+coalesce(length(CAST(m.tool_name AS BLOB)),0)"
        "+coalesce(length(CAST(m.tool_use_id AS BLOB)),0)<=? ORDER BY seq",
        (session_id, session_id, through_seq, _DRAFT_RECORDS, selection, selection, _RECORD_BYTES),
    )


@dataclass(frozen=True)
class _SelectedGroup:
    terminal: VersionedTerminal
    conflict: bool
    missing: str | None
    digest: str


@dataclass
class _GroupProofs:
    """Keep selected proof usable when the optional session-wide audit is too large."""

    session_id: str
    through_seq: int
    evidence: AcpGroupEvidence | None = None
    selected: _SelectedGroup | None = None
    installation: tuple[str, str, bool, list[str] | None] | None = None

    async def select_installation(
        self, tx: Transaction, item: AcpNativeInputEvidence, expired: Callable[[], int],
    ) -> None:
        """Bind only the selected original group, independently of a saved answer."""
        from .db.sessions import AcpHistoryReport, _read_acp_history_members

        if not item.thread_id or item.steer_contract is None:
            return
        owner = item.owner_request_id or item.input_id
        report = AcpHistoryReport()
        members = await _read_acp_history_members(
            tx, self.session_id, item.thread_id, self.through_seq, expired,
            history_report=report, selected_attempt=(owner, item.attempt_id),
        )
        if members is None:
            raise RuntimeRecordError("input_unconfirmed")
        report.add_members(self.session_id, members)
        if report.states:
            self.installation = (owner, item.attempt_id, bool(members), report.unverified)

    async def load(self, tx: Transaction) -> None:
        from .db.sessions import bounded_acp_group_evidence

        self.evidence = await bounded_acp_group_evidence(tx, self.session_id, self.through_seq)

    async def select(self, tx: Transaction, terminal: VersionedTerminal, saved: tuple[Any, ...]) -> None:
        from .db.sessions import bounded_acp_group_evidence

        scope = AcpGroupScope.from_terminal(terminal)
        evidence = await bounded_acp_group_evidence(tx, self.session_id, scope.seq, scopes=[scope])
        conflict = self._member_conflict(terminal, evidence)
        answer = terminal.fact.answer
        rows = await _draft_rows(tx, self.session_id, self.through_seq, selected=answer.message_seqs if answer else [])
        result = committed_versioned_result(terminal.outcome.request_id, terminal, None, rows)
        # Bind the whole bounded terminal used for the draft. Its content,
        # metadata and tool input jointly determine the answer and exit risks.
        digest = hashlib.sha256()
        for field in saved[3:6]:
            if field is None:
                digest.update(b"\x00")
            else:
                raw = field.encode() if isinstance(field, str) else field
                digest.update(b"\x01" + hashlib.sha256(raw).digest())
        digest.update(json.dumps(result.fragments).encode())
        self.selected = _SelectedGroup(terminal, conflict, result.missing, digest.hexdigest())

    def check(self, terminal: VersionedTerminal) -> VersionedTerminal:
        if self.selected is not None and self.selected.terminal == terminal:
            conflict = self.selected.conflict
        elif self.evidence is not None:
            conflict = self._member_conflict(terminal, self.evidence)
        else:
            raise RuntimeRecordError()
        return replace(terminal, invalid_reference=True) if conflict else terminal

    def _member_conflict(self, terminal: VersionedTerminal, evidence: AcpGroupEvidence) -> bool:
        try:
            issue = acp_group_input_issue(terminal, self.session_id, evidence)
        except (ValueError, TypeError, KeyError, RecursionError):
            raise RuntimeRecordError() from None
        if issue == "opening":
            raise RuntimeRecordError("input_unconfirmed")
        return issue == "member"


@dataclass(frozen=True)
class HandoffSelection:
    attempt: str | None
    carrier: str | None
    message: SelectedMessage | None
    incomplete: bool
    native_root: str | None = None


async def _select_input(
    tx: Transaction, session_id: str, backend: str, request: str, attempt: str | None,
    groups: _GroupProofs, expired: Callable[[], int],
) -> HandoffSelection:
    """The input owns the goal. Only a proven carrier may supply its result or missing attempt."""
    from .db.sessions import can_follow_carrier

    ledger = await tx.fetch_one(
        "SELECT json_extract(payload,'$.source'),json_extract(payload,'$.operation.kind'),delivery_state,"
        "execution_owner,CASE WHEN length(CAST(native_inputs AS BLOB))<=? THEN native_inputs END "
        "FROM client_submissions WHERE session_id=? AND request_id=?", (_EVIDENCE_BYTES, session_id, request),
    )
    origin, operation, delivery, owner, native = ledger or (None, None, None, None, "[]")
    if native is None:
        raise ConversationHandoffReadIncomplete()
    message, missing = None, False
    if operation != "compact" and origin in (None, "human"):
        message, missing = await _selected_message(tx, session_id, request, delivery=delivery)
    copied = message.copied_input if message else None
    if copied is not None:
        delivery, owner = copied["delivery_state"], copied.get("execution_owner")
        native = json.dumps(copied["native_inputs"])
    carrier = owner or request
    copied_opening = (copied is not None and copied["execution_state"] == "unknown" and delivery == "unknown"
                      and backend == "antigravity-cli" and carrier == request)
    if copied is not None and copied.get("execution_state") != "done" and not copied_opening:
        # A later local terminal with the same number cannot complete a cut prefix.
        carrier = None
    elif carrier != request and (delivery is None or not await can_follow_carrier(
        tx, session_id, request, carrier, delivery, acp=backend == "antigravity-cli", native_inputs=native,
    )):
        carrier = None
    elif copied is not None and carrier != request and not await _copied_carrier_matches(
        tx, session_id, carrier, copied["source_session_id"],
    ):
        return HandoffSelection(attempt, None, None, True)
    root = None
    try:
        entries = [decode_native_input(item) for item in _runtime_json(native)]
        if entries:
            attempt = attempt or entries[-1].attempt_id
            matches = [item for item in entries if item.attempt_id == attempt and item.input_id == request]
            if len(matches) != 1:
                raise RuntimeRecordError()
            item = matches[0]
            if carrier != request and item.state != "accepted":
                carrier = None
            if ledger and isinstance(item, AcpNativeInputEvidence) and item.state in {"accepted", "unknown"}:
                root = item.native_session_id
                if backend == "antigravity-cli" and copied is None:
                    await groups.select_installation(tx, item, expired)
        if carrier is not None and (not entries or backend == "antigravity-cli"):
            # Native delivery can prove an attempt independently, but cannot
            # prove that a saved group answer belongs to this opening.
            terminal = await tx.fetch_one(
                f"SELECT {FACT_COLUMNS} FROM messages t {_TERMINAL_BODY}"
                "WHERE t.session_id=? AND t.terminal_request_id=?", (_EVIDENCE_BYTES, session_id, carrier),
            )
            if terminal is None and ledger is None and copied is None:
                raise ConversationHandoffChanged()
            if terminal is not None:
                if terminal[0] is None:
                    raise RuntimeRecordError()
                fact = runtime_fact_row(terminal, separate_answer=True)
                parsed = _inspect_saved_terminal(fact, backend, native_attempt=attempt if entries else None)
                if copied_opening and not (parsed and parsed.requires_acp_opening):
                    return HandoffSelection(attempt, None, message, missing)
                if parsed and parsed.needs_acp_input_check:
                    await groups.select(tx, parsed, terminal)
                if entries:
                    return HandoffSelection(attempt, carrier, message, missing, root)
                result = _saved_outcome(fact, backend, groups, parsed=parsed)
                if carrier != request and result.acp_group:
                    raise RuntimeRecordError()
                saved = result.attempt
                if attempt is not None and attempt != saved:
                    raise RuntimeRecordError()
                attempt = saved
            elif not entries and attempt is not None:
                raise RuntimeRecordError()
        elif not entries and attempt is not None:
            raise RuntimeRecordError()
    except ConversationHandoffChanged:
        raise
    except (ValueError, TypeError):
        return HandoffSelection(attempt, None, None, True)
    return HandoffSelection(attempt, carrier, message, missing, root)


@dataclass(frozen=True)
class HandoffSnapshot:
    source: ConversationHandoffSource
    working_dir: str
    directory: os.stat_result
    backend: str
    through_id: int
    through_seq: int
    message_count: int
    native_id: str | None
    selection: HandoffSelection
    groups: _GroupProofs


@dataclass
class HandoffVerification:
    """Only the reserved history writer can advance this creation's reviewed snapshot."""

    snapshot: HandoffSnapshot
    user_id: str | None

    async def recheck(self, tx: Transaction) -> None:
        await require_handoff_source(tx, self.snapshot.source, self.user_id, self.snapshot.working_dir)

    async def after_confirmation(self, tx: Transaction) -> HandoffSnapshot:
        source = self.snapshot.source
        updated = await handoff_snapshot(tx, source.session_id, self.user_id,
                                         request_id=source.request_id, attempt_id=source.attempt_id)
        if updated is None or not os.path.samestat(updated.directory, self.snapshot.directory):
            raise ConversationHandoffChanged()
        return updated


async def handoff_snapshot(
    tx: Transaction, session_id: str, user_id: str | None, *, request_id: str | None = None, attempt_id: str | None = None,
) -> HandoffSnapshot | None:
    identity = await tx.fetch_one(
        "SELECT working_dir,backend,claude_session_id,configuration_version,agent_id,archived FROM sessions "
        "WHERE id=? AND user_id IS ? AND fork_status IS NOT 'initializing' AND fork_status IS NOT 'reverting'",
        (session_id, user_id),
    )
    if identity is None:
        return None
    try:
        async with tx.optional_read(_HANDOFF_READ_SECONDS) as expired:
            messages = await tx.fetch_all(
                "SELECT id,seq FROM messages WHERE session_id=? ORDER BY seq DESC LIMIT ?", (session_id, _DRAFT_RECORDS + 1),
            )
            input_state = await tx.fetch_one(
                "SELECT coalesce(max(rowid),0),count(*),coalesce(sum(state_version),0) "
                "FROM client_submissions WHERE session_id=?", (session_id,),
            )
            original = await tx.fetch_one(
                "SELECT i.request_id,coalesce(json_extract(i.native_inputs,'$[#-1].attempt_id'),"
                "CASE WHEN json_valid(m.tool_input) THEN json_extract(m.tool_input,'$.attempt_context.attempt_id') END) "
                "FROM client_submissions i LEFT JOIN messages m ON m.session_id=i.session_id AND m.terminal_request_id=i.request_id "
                "WHERE i.session_id=? AND i.execution_owner=i.request_id ORDER BY i.rowid DESC LIMIT 1", (session_id,),
            )
            request = request_id if request_id is not None else original[0] if original else None
            groups = _GroupProofs(session_id, messages[0][1] if messages else -1)
            selection = (await _select_input(tx, session_id, identity[1], request, attempt_id, groups, expired)
                         if request is not None else HandoffSelection(None, None, None, False))
            if expired():
                raise OptionalReadBudgetExceeded()
            selected = (request, selection.attempt) if request is not None else None
            native_id = identity[2]
            if identity[1] == "antigravity-cli" and selected is not None:
                native_id = selection.native_root or (identity[2] if selected == original else None)
    except OptionalReadBudgetExceeded:
        raise ConversationHandoffReadIncomplete() from None
    user = await tx.fetch_one("SELECT extra_roots FROM users WHERE id=? AND disabled_at IS NULL", (user_id,))
    if user is None:
        raise ConversationHandoffAuthorityChanged()
    try:
        with open_session_working_directory(identity[0], paths_for(user_id).workspace, decode_extra_roots(user[0])) as fd:
            directory = os.fstat(fd)
    except (OSError, WorkingDirectoryUnavailable) as error:
        raise ConversationHandoffAuthorityChanged() from error
    through_id, through_seq = messages[0] if messages else (0, -1)
    facts = [session_id, identity, messages, input_state, original, selected, directory.st_dev, directory.st_ino]
    if groups.installation is not None:
        facts.append(groups.installation)
    if (proof := groups.selected) is not None:
        # A correction can change the reviewed answer without adding a row
        # or updating the opening submission's version.
        checked = proof.terminal
        facts.append((checked.fact.seq, checked.outcome.request_id, checked.fact.metadata.attempt_id,
                      checked.outcome.status, checked.invalid_reference, proof.conflict, proof.missing, proof.digest))
    if selection.carrier != request or selection.incomplete:
        facts.append((selection.carrier, selection.incomplete))
    if (message := selection.message) is not None:
        facts.append((message.row_id, message.seq, message.digest))
    revision = hashlib.sha256(json.dumps(facts).encode()).hexdigest()
    return HandoffSnapshot(
        ConversationHandoffSource(session_id=session_id, request_id=request, attempt_id=selection.attempt, revision=revision),
        identity[0], directory, identity[1], through_id, through_seq, len(messages), native_id, selection, groups,
    )


async def require_handoff_source(
    tx: Transaction, source: ConversationHandoffSource, user_id: str | None, working_dir: str,
) -> HandoffSnapshot:
    snapshot = await handoff_snapshot(tx, source.session_id, user_id, request_id=source.request_id, attempt_id=source.attempt_id)
    if snapshot is None or snapshot.selection.incomplete or snapshot.source != source or snapshot.working_dir != working_dir:
        raise ConversationHandoffChanged()
    return snapshot


async def unconfirmed_history_writers(
    tx: Transaction, manager: SessionManagerBase, source_id: str, *, preparing_request: str | None = None,
) -> bool:
    from .app_writers import input_key
    from .db.applications import writer_blocked

    # A spent generation is installation evidence only if initialization
    # verified retirement. Standalone runs must prove each relevant exit.
    # A receiving ticket has already claimed its own input before observing
    # history. Only that claim, without a process or delivery, is not a writer.
    try:
        async with tx.optional_read(_HANDOFF_READ_SECONDS) as expired:
            if await writer_blocked(tx, source_id):
                return True
            receipts = manager.input_database().retired_app_inputs
            cursor = await tx.execute(
                "SELECT request_id,execution_generation,execution_boot,process_group FROM client_submissions "
                "WHERE session_id=? AND execution_owner=request_id AND execution_generation IS NOT NULL "
                "AND (execution_generation!=? OR execution_state='unknown' "
                "OR (execution_state='running' AND request_id IS NOT ?) "
                "OR process_group IS NOT NULL OR delivery_state!='none')",
                (source_id, manager._dispatch_generation, preparing_request),
            )
            try:
                while writers := await cursor.fetchmany(32):
                    for request_id, generation, boot, group in writers:
                        if expired():
                            raise OptionalReadBudgetExceeded()
                        if receipts and input_key(source_id, request_id, generation, boot, group) in receipts:
                            continue
                        if generation not in manager._retired_dispatch_generations and not process_group_exited(group, boot):
                            return True
            finally:
                # Transaction.finish would drain unread rows outside the optional read budget.
                await cursor.close()
    except OptionalReadBudgetExceeded:
        raise ConversationHandoffReadIncomplete() from None
    return False


async def unconfirmed_handoff_writers(
    tx: Transaction, manager: SessionManagerBase, snapshot: HandoffSnapshot,
) -> bool:
    source_id = snapshot.source.session_id
    return await unconfirmed_history_writers(tx, manager, source_id) or manager.has_unretired_writer(source_id)


async def check_opening_handoff(
    tx: Transaction, manager: SessionManagerBase, session: Session, source: ConversationHandoffSource | None,
    *, human_opening: bool, executing_request: str | None = None,
) -> tuple[str, os.stat_result]:
    """Check the saved destination binding and the original writer in one transaction."""
    from .agent_configuration import decode_agent_configuration
    from .harness.model_settings import effective_settings

    row = await tx.fetch_one(
        "SELECT s.fork_metadata,s.defaults_source,s.credential_id,a.backend,a.credential_id FROM sessions s "
        "JOIN agents a ON a.id=s.agent_id AND a.user_id=s.user_id AND a.archived=0 "
        "WHERE s.id=? AND s.user_id IS ? AND s.working_dir=? AND s.archived=0 AND s.agent_id=? AND s.backend=?",
        (session.id, session.user_id, session.working_dir, session.agent_id, session.backend),
    )
    if row is None or source is None or not human_opening:
        raise ConversationHandoffChanged()
    bound = conversation_handoff_source(row[0])
    if bound is None or bound.session_id != source.session_id or source.session_id == session.id:
        raise ConversationHandoffChanged()
    if executing_request is not None and source != bound:
        raise ConversationHandoffChanged()
    current = await tx.fetch_one(
        "SELECT request_id FROM client_submissions WHERE session_id=? AND (execution_state IN ('pending','running') "
        "OR execution_state='unknown' AND json_extract(payload,'$.handoff_source') IS NOT NULL) LIMIT 1",
        (session.id,),
    )
    if executing_request is None and current is not None:
        raise ConversationHandoffPending()
    if executing_request is None:
        # Admission resolves the saved defaults in this transaction. The first
        # write checks the credential actually captured for that execution.
        assert session.agent_id is not None
        agent = decode_agent_configuration(session.agent_id, {"backend": row[3], "credential_id": row[4]})
        target = {"backend": session.backend, "defaults_source": row[1], "credential_id": row[2]}
        credential = effective_settings(target, agent)["credential_id"]
        try:
            await manager.input_database().require_run_authority_in(tx, session.user_id, credential, session.backend)
        except ValueError as error:
            raise ConversationHandoffAuthorityChanged() from error
    if executing_request is not None and (current is None or current[0] != executing_request):
        raise ConversationHandoffChanged()
    snapshot = await require_handoff_source(tx, source, session.user_id, session.working_dir)
    if await unconfirmed_handoff_writers(tx, manager, snapshot):
        raise ConversationHandoffNotRetired()
    # A saved binding proves the reviewed selection, not that all history
    # is still readable. Check at both admission and the first business write.
    report = await _history_report(tx, snapshot)
    if report.limited:
        raise ConversationHandoffReadIncomplete()
    if source != bound:
        metadata = json.loads(row[0])
        metadata.pop("acp_history_unverified", None)
        if (unverified := report.unverified) is not None:
            metadata["acp_history_unverified"] = unverified
        return json.dumps(metadata), snapshot.directory
    return row[0], snapshot.directory


async def _history_report(tx: Transaction, snapshot: HandoffSnapshot) -> AcpHistoryReport:
    """Read copies and all retained original roots without contacting the provider."""
    from .db.sessions import (
        AcpHistoryReport,
        _read_acp_history_members,
        retained_history_roots,
    )

    report = AcpHistoryReport()
    if snapshot.backend != "antigravity-cli":
        return report
    session_id = snapshot.source.session_id
    # The selected attempt was checked in this snapshot. Keep its known
    # risks even if an unrelated group exhausts the broader scan's budget.
    if snapshot.groups.installation is not None:
        owner, attempt, _, unverified = snapshot.groups.installation
        for member_id in unverified or ():
            report.add(session_id, owner, attempt, member_id, "unknown")
    try:
        async with tx.optional_read(_HANDOFF_READ_SECONDS) as expired:
            cursor = await tx.execute(
                "SELECT seq,CASE WHEN length(CAST(tool_input AS BLOB))<=? THEN CAST(tool_input AS BLOB) END FROM messages "
                "WHERE session_id=? AND role='user' AND type='text' AND seq<=? AND tool_input IS NOT NULL ORDER BY seq",
                (_EVIDENCE_BYTES, session_id, snapshot.through_seq),
            )
            try:
                while batch := await cursor.fetchmany(8):
                    for seq, raw in batch:
                        if expired():
                            raise OptionalReadBudgetExceeded()
                        if raw is None:
                            report.limited = True
                        else:
                            report.add_saved(seq, raw)
            finally:
                await cursor.close()
    except OptionalReadBudgetExceeded:
        report.limited = True
    try:
        async with tx.optional_read(_HANDOFF_READ_SECONDS) as expired:
            roots = await retained_history_roots(tx, session_id, snapshot.through_seq)
            for root in roots:
                if expired():
                    raise OptionalReadBudgetExceeded()
                members = await _read_acp_history_members(
                    tx, session_id, root, snapshot.through_seq, expired, history_report=report,
                )
                if members is None:
                    report.limited = True
                    continue
                report.add_members(session_id, members)
    except OptionalReadBudgetExceeded:
        report.limited = True
    except ValueError:
        raise RuntimeRecordError("invalid_acp_history_installation") from None
    return report


@dataclass(frozen=True)
class SavedOutcome:
    seq: int
    attempt: str | None
    status: str
    incomplete: bool
    effect: str | None
    versioned: VersionedTerminal | None

    @property
    def acp_group(self) -> bool:
        return self.versioned is not None and acp_group_source(self.versioned.fact.record.source)

    def answer_unverified(self, rows: list[Any], selected: _SelectedGroup | None) -> bool:
        """Check only the selected answer against the existing bounded capture."""
        if self.versioned is None:
            return False
        if selected is not None and selected.terminal.fact == self.versioned.fact:
            return selected.conflict or selected.missing is not None
        answer = self.versioned.fact.answer
        seqs = set(answer.message_seqs) if answer else set()
        bodies = (row for row in rows if row[0] in seqs)
        return committed_versioned_result(self.versioned.outcome.request_id, self.versioned, None, bodies).missing is not None


def _inspect_saved_terminal(
    terminal: dict[str, Any], backend: str, *, native_attempt: str | None = None,
) -> VersionedTerminal | None:
    group = requires_acp_opening(terminal, backend)
    if group or has_versioned_record(terminal["type"], terminal["content"], terminal["runtime_metadata"]):
        try:
            parsed = inspect_runtime_terminal(terminal, backend)
        except RuntimeRecordError:
            if native_attempt is not None and not group:
                return None  # An ordinary receipt can prove the goal without a readable result.
            raise
        if native_attempt is not None and parsed.fact.metadata.attempt_id != native_attempt:
            return None
        if group and (not acp_group_source(parsed.fact.record.source) or parsed.acp_group_owner_session_id is None):
            raise RuntimeRecordError()
        return parsed
    return None


def _saved_outcome(
    terminal: dict[str, Any], backend: str, groups: _GroupProofs, *, parsed: VersionedTerminal | None = None,
) -> SavedOutcome:
    request_id = terminal["terminal_request_id"]
    parsed = parsed or _inspect_saved_terminal(terminal, backend)
    outcome = parsed.outcome if parsed else inspect_legacy_turn_outcome(terminal["content"])
    if terminal["role"] != "system" or terminal["type"] != "result" or outcome.request_id != request_id:
        raise RuntimeRecordError()
    attempt = _terminal_attempt(request_id, terminal["tool_input"])
    incomplete = outcome.recording_integrity != "complete"
    if parsed and parsed.needs_acp_input_check:
        parsed = groups.check(parsed)
    effect = None
    if backend == "antigravity-cli":
        # An invalid answer cannot prove ACP exit, but the terminal identity
        # and business outcome were independently validated above.
        exit = (None if parsed and parsed.invalid_reference
                else validate_acp_resume_exit_terminal(terminal, backend, parsed=parsed))
        if exit is None:
            effect = "The saved terminal has no verified ACP exit. Writer retirement and effects require evidence."
        elif not (exit.effects_settled and exit.observations_complete and not incomplete):
            effect = "The saved attempt still has unresolved tool or child effects or missing observations."
    return SavedOutcome(terminal["seq"], attempt, outcome.status, incomplete, effect, parsed)


async def _read_unresolved(
    tx: Transaction, snapshot: HandoffSnapshot, captured: dict[str, SavedOutcome],
    attempts: list[str], effects: dict[str, SavedOutcome], omitted_terminals: dict[str, int],
) -> None:
    """Apply presentation limits after comparing each delivery with its own terminal."""
    from .db.sessions import can_follow_carrier, read_quiet_deliveries

    # Reserve at least half the read window for the notices themselves.
    quiet = set()
    remaining = _HANDOFF_READ_SECONDS
    if snapshot.backend == "antigravity-cli" and snapshot.groups.evidence is not None:
        start = time.monotonic()
        try:
            async with tx.optional_read(remaining / 2) as expired:
                proved = await read_quiet_deliveries(tx, snapshot.source.session_id, expired, evidence=snapshot.groups.evidence)
                if not expired():
                    quiet = proved
        except OptionalReadBudgetExceeded:
            pass
        remaining = max(remaining / 2, remaining - (time.monotonic() - start))
    async with tx.optional_read(remaining) as expired:
        cursor = await tx.execute(
            "SELECT i.request_id,i.delivery_state,i.execution_state,i.execution_owner,"
            "CASE WHEN length(CAST(i.native_inputs AS BLOB))<=? THEN i.native_inputs END,"
            f"t.seq,{FACT_COLUMNS} FROM client_submissions i LEFT JOIN messages t ON t.session_id=i.session_id "
            f"AND t.terminal_request_id=coalesce(i.execution_owner,i.request_id) {_TERMINAL_BODY}"
            "WHERE i.session_id=? AND (i.execution_state<>'withdrawn' OR i.delivery_state<>'none') "
            "ORDER BY i.rowid DESC", (_RECORD_BYTES, _RECORD_BYTES, snapshot.source.session_id),
        )
        try:
            while batch := await cursor.fetchmany(32):
                for request, delivery, state, owner, native, seq, *row in batch:
                    if expired() or native is None:
                        raise OptionalReadBudgetExceeded()
                    carrier = owner or request
                    terminal = captured.get(carrier)
                    if terminal is None and row[0] is not None:
                        try:
                            terminal = _saved_outcome(runtime_fact_row(row, separate_answer=True), snapshot.backend, snapshot.groups)
                        except RuntimeRecordError:
                            pass  # A damaged outcome cannot settle a delivery.
                    if terminal is None and seq is not None and len(omitted_terminals) < 17:
                        omitted_terminals[carrier] = seq
                    if terminal and terminal.effect and len(effects) < 17:
                        effects[carrier] = terminal
                    if len(attempts) >= 17:
                        if len(effects) >= 17 or snapshot.backend != "antigravity-cli":
                            return
                        continue
                    if terminal and carrier != request and (terminal.acp_group or not await can_follow_carrier(
                        tx, snapshot.source.session_id, request, carrier, delivery,
                        acp=snapshot.backend == "antigravity-cli", native_inputs=native,
                    )):
                        terminal = None
                    entries = [decode_native_input(item) for item in json.loads(native)]
                    deliveries = {item.attempt_id: "confirmed" if item.state == "accepted" else "unknown"
                                  for item in entries if item.input_id == request and item.state in {"accepted", "unknown"}}
                    if not deliveries:
                        deliveries[entries[-1].attempt_id if entries else ""] = delivery
                    for attempt, observed in deliveries.items():
                        if delivery == "unknown" and (not entries or attempt == entries[-1].attempt_id):
                            observed = "unknown"
                        if observed != "unknown" and terminal and (not attempt or terminal.attempt == attempt):
                            continue
                        if observed == "unknown" and (request, attempt) in quiet:
                            continue
                        detail = {"confirmed": "delivery confirmed, outcome unverified",
                                  "unknown": "delivery unknown", "none": "no delivery record"}[observed]
                        label = f", attempt `{attempt}`" if attempt else ""
                        attempts.append(f"- Request `{request}`{label}: {state}, {detail}.")
                        if len(attempts) >= 17:
                            break
        finally:
            await cursor.close()


async def build_handoff_draft(
    tx: Transaction, manager: SessionManagerBase, snapshot: HandoffSnapshot,
) -> ConversationHandoffDraft:
    source, backend = snapshot.source, snapshot.backend
    rows = await _draft_rows(tx, source.session_id, snapshot.through_seq)
    omitted = max(0, min(snapshot.message_count, _DRAFT_RECORDS) - len(rows))
    omitted_terminals: dict[str, int] = {}
    carrier = snapshot.selection.carrier
    if carrier and not any(row[6] == carrier for row in rows):
        selected = await tx.fetch_one(
            f"SELECT t.seq,{FACT_COLUMNS},NULL,NULL,NULL FROM messages t {_TERMINAL_BODY}"
            "WHERE t.session_id=? AND t.terminal_request_id=?",
            (_RECORD_BYTES, source.session_id, carrier),
        )
        if selected is not None:
            if selected[1] is None:
                omitted_terminals[carrier] = selected[0]
            else:
                rows.insert(0, selected[1:])
    base = f"/api/sessions/{quote(source.session_id, safe='')}"

    def link(seq: int) -> str:
        return f"[message {seq}]({base}/messages/{seq})"

    nearby = None
    limited = False
    if backend == "antigravity-cli" and snapshot.groups.evidence is None:
        try:
            async with tx.optional_read(_HANDOFF_READ_SECONDS) as expired:
                await snapshot.groups.load(tx)
                if expired():
                    raise OptionalReadBudgetExceeded()
        except (OptionalReadBudgetExceeded, RuntimeRecordError):
            snapshot.groups.evidence = None
            limited = True
    terminals: dict[str, SavedOutcome] = {}
    missing_decisions = []
    tools: list[dict[str, Any]] = []
    for row in rows:
        try:
            fact = runtime_fact_row(row[:7], separate_answer=True)
            if fact["type"] == "text" and fact["role"] == "user" and isinstance(fact["content"], str):
                context = (fact["tool_input"] or {}).get("request_context", {}) if isinstance(fact["tool_input"], dict) else {}
                if isinstance(context, dict) and context.get("source") in (None, "human"):
                    if source.request_id is None or context.get("request_id") != source.request_id:
                        nearby = fact
            if fact["terminal_request_id"] is not None:
                terminals[fact["terminal_request_id"]] = _saved_outcome(fact, backend, snapshot.groups)
            if fact["type"] == "question_closed" and isinstance(fact["tool_input"], dict):
                resolution = fact["tool_input"].get("question_resolution")
                if (fact["tool_input"].get("reason") == "needs_input" and isinstance(resolution, dict)
                        and resolution.get("request_id") == source.request_id and isinstance(fact["content"], str)):
                    missing_decisions.append((fact["seq"], fact["content"]))
            if fact["type"] in {"tool_use", "tool_result", "tool_patch"}:
                fact.update(tool_name=row[7], tool_use_id=row[8], is_error=bool(row[9]))
                metadata = RuntimeMetadata.model_validate(fact["runtime_metadata"])
                if metadata.record is not None:
                    inspect_runtime_fact(fact, backend)
                elif not metadata.tool_call_id:
                    continue  # Unscoped legacy calls cannot prove a result belongs to this attempt.
                fact["runtime_metadata"] = metadata.model_dump(exclude_none=True)
                tools.append(fact)
        except (RuntimeRecordError, ValidationError):
            omitted += 1
    raw_ids = sorted({(row["runtime_metadata"]["request_id"], row["runtime_metadata"]["attempt_id"], row["tool_use_id"])
                      for row in tools if row["tool_use_id"]})
    raw_openings = {}
    attempts: list[str] = []
    effects = {key: value for key, value in terminals.items() if value.effect}
    try:
        async with tx.optional_read(_HANDOFF_READ_SECONDS):
            if raw_ids:
                scope = await tx.fetch_all(
                    "WITH captured(request,attempt,raw) AS MATERIALIZED (SELECT json_extract(value,'$[0]'),"
                    "json_extract(value,'$[1]'),json_extract(value,'$[2]') FROM json_each(?)) "
                    "SELECT request,attempt,raw,count(*) FROM messages m JOIN captured c ON m.tool_use_id=c.raw "
                    "AND CASE WHEN json_valid(m.runtime_metadata) THEN json_extract(m.runtime_metadata,'$.request_id')=c.request "
                    "AND json_extract(m.runtime_metadata,'$.attempt_id')=c.attempt END "
                    "WHERE m.session_id=? AND m.seq<=? AND (m.type='tool_use' OR (m.type='tool_patch' "
                    "AND CASE WHEN json_valid(m.content) THEN json_extract(m.content,'$.mode')='snapshot' END)) "
                    "GROUP BY request,attempt,raw", (json.dumps(raw_ids), source.session_id, snapshot.through_seq),
                )
                raw_openings = {(request, attempt, raw): count for request, attempt, raw, count in scope}
    except OptionalReadBudgetExceeded:
        limited = True
    try:
        await _read_unresolved(tx, snapshot, terminals, attempts, effects, omitted_terminals)
    except OptionalReadBudgetExceeded:
        limited = True
    history = await _history_report(tx, snapshot)
    unverified_history = history.unverified
    retirement = "Writer retirement is checked again before sending."
    try:
        if await unconfirmed_handoff_writers(tx, manager, snapshot):
            retirement = "The original writer is still active or lacks verified retirement. Stop it and wait before sending."
    except ConversationHandoffReadIncomplete:
        retirement = "The read budget did not establish writer retirement. It is checked again before sending."
    tools_seen, files, unmatched = recorded_handoff_evidence(tools, backend, raw_openings)
    goal = snapshot.selection.message
    context_lines = []
    if goal is None or goal.human_excerpt is None:
        goal_text = ("The selected input, attempt or goal location could not be verified. Handoff is blocked."
                     if snapshot.selection.incomplete else "No saved human goal for this selection. Confirm the goal before continuing.")
        if nearby is not None:
            context_lines = ["", f"## Nearby human context from {link(nearby['seq'])}",
                             _quoted_excerpt(nearby["content"])]
    else:
        goal_text = f"Saved user goal from {link(goal.seq)}:\n\n" + _quoted_excerpt(goal.human_excerpt)
    progress = "The selected request has no verified terminal in the captured window."
    terminal = terminals.get(carrier or "")
    if (terminal and (carrier == source.request_id or not terminal.acp_group)
            and (source.attempt_id is None or terminal.attempt == source.attempt_id)):
        progress = f"Saved outcome at {link(terminal.seq)}: {terminal.status}."
        if carrier != source.request_id:
            progress = (f"Carrier request `{carrier}`. {progress} "
                        "This outcome does not prove the model used the additional input.")
        if terminal.incomplete:
            progress += " The execution record is incomplete."
        if terminal.answer_unverified(rows, snapshot.groups.selected):
            progress += " The saved answer could not be verified within this capture."
    lines = [
        "# Continue this work",
        f"- Original [conversation {source.session_id}]({base}?view=browser)",
        f"- Original request `{source.request_id or 'unknown'}`, attempt `{source.attempt_id or 'unknown'}`",
        f"- Working directory `{snapshot.working_dir}`",
        f"- Source revision `{source.revision}`, through saved row {snapshot.through_id}",
        "", "## Goal", goal_text, *context_lines, "", "## Verified progress", progress,
        *(f"- {_excerpt(name, 160)}: {link(start)} → {link(end)}" for name, start, end in tools_seen[-16:]),
        "", "## Recorded file evidence",
        *(f"- `{_excerpt(path, 300)}` at {link(seq)}" for path, seq in sorted(set(files))[:16]),
        "" if files else "No verified file change was found in the captured window.",
        "", "## Unknown inputs and unresolved effects",
        *attempts[:16],
        *(f"- Request `{request}`: terminal omitted at {link(seq)}. Outcome and external effects could not be verified."
          for request, seq in list(omitted_terminals.items())[:16]),
        *(f"- Request `{request}`: native history installation is unknown." for request in (unverified_history or [])[:16]),
        *([f"- Unpaired or ambiguous tool openings: {', '.join(link(seq) for seq in unmatched[-16:])}."] if unmatched else []),
        *(f"- Request `{request}`, attempt `{item.attempt or 'unknown'}` at {link(item.seq)}: {item.effect}"
          for request, item in list(effects.items())[:16]),
        "External effects remain limited to saved evidence.", retirement,
        "", "## Continue after review",
        *(f"- Missing decision recorded at {link(seq)}: {_excerpt(body.rsplit('Missing decision:', 1)[-1].strip(), 600)}"
          for seq, body in missing_decisions[-6:]),
        "- Confirm the remaining goal and any missing inputs. Add the next action here before sending.",
        "- Recheck unresolved effects and current file contents before repeating an earlier operation.",
        "", "## Capture boundary",
        f"Based on at most the last {_DRAFT_RECORDS} saved message rows and selected evidence.",
        *([f"{omitted} oversized or unreadable rows omitted from the recent window."] if omitted else []),
        "Tool and file evidence shows up to 16 entries per section. Live output, current file bytes, and provider-only effects are outside this capture.",
    ]
    if len(attempts) > 16:
        lines.append("Additional unresolved inputs omitted after 16 entries. Check the original conversation.")
    if max(len(tools_seen), len(set(files)), len(unmatched)) > 16 or len(missing_decisions) > 6:
        lines.append("Additional tool, file or decision entries were omitted.")
    if max(len(effects), len(omitted_terminals), len(unverified_history or [])) > 16:
        lines.append("Additional unresolved effects or history observations omitted after 16 entries per section.")
    if snapshot.message_count > _DRAFT_RECORDS:
        lines.append("Earlier saved messages were omitted except for selected evidence and unresolved work.")
    if "conflict" in history.states.values():
        lines.append("Conflicting history observations remain unverified. Check the original input and attempt.")
    if limited or history.limited:
        lines.append("The read budget was reached. Some tool pairings or unresolved inputs could not be checked.")
    return ConversationHandoffDraft(source=source, working_dir=snapshot.working_dir, prompt="\n".join(lines),
                                    acp_history_unverified=unverified_history)


def _excerpt(text: str, limit: int) -> str:
    return text[:limit] + (" … [excerpt]" if len(text) > limit else "")


def _quoted_excerpt(text: str) -> str:
    excerpt = _excerpt(text, _GOAL_CHARS)
    return "\n".join(f"> {line}" for line in excerpt.splitlines())
