"""Read saved conversation evidence for a same-directory opening."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from pydantic import ValidationError

from .db.transaction import OptionalReadBudgetExceeded
from .execution_identity import process_group_exited
from .fork_helpers import recorded_handoff_evidence
from .models import ConversationHandoffDraft, RuntimeMetadata
from .runtime_record_reads import (
    FACT_COLUMNS,
    RuntimeRecordError,
    inspect_legacy_turn_outcome,
    inspect_runtime_fact,
    inspect_runtime_terminal,
    runtime_fact_row,
    validate_acp_resume_exit_terminal,
)
from .runtime_records import has_versioned_record
from .session_operations import ConversationHandoffSource
from .submission_models import AcpNativeInputEvidence, decode_native_input

if TYPE_CHECKING:
    from .db.transaction import Transaction
    from .sessions.base import Session, SessionManagerBase

_DRAFT_RECORDS = 64
_RECORD_BYTES = 16_384
_HANDOFF_READ_SECONDS = 0.12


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
class HandoffSnapshot:
    source: ConversationHandoffSource
    working_dir: str
    backend: str
    through_id: int
    through_seq: int
    message_count: int
    native_id: str | None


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
        async with tx.optional_read(_HANDOFF_READ_SECONDS):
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
            selected = original
            if request_id is not None and (original is None or original[0] != request_id
                                           or attempt_id is not None and original[1] != attempt_id):
                selected = await tx.fetch_one(
                    "SELECT target.request_id,coalesce(?,json_extract(i.native_inputs,'$[#-1].attempt_id'),"
                    "CASE WHEN json_valid(m.tool_input) THEN json_extract(m.tool_input,'$.attempt_context.attempt_id') END) "
                    "FROM (SELECT ? AS request_id) target "
                    "LEFT JOIN client_submissions i ON i.session_id=? AND i.request_id=target.request_id "
                    "LEFT JOIN messages m ON m.session_id=? AND m.terminal_request_id=target.request_id "
                    "WHERE (i.request_id IS NOT NULL OR m.terminal_request_id IS NOT NULL) AND (? IS NULL "
                    "OR CASE WHEN json_valid(m.tool_input) THEN json_extract(m.tool_input,'$.attempt_context.attempt_id')=? END "
                    "OR EXISTS (SELECT 1 FROM json_each(i.native_inputs) WHERE json_extract(value,'$.attempt_id')=?))",
                    (attempt_id, request_id, session_id, session_id, attempt_id, attempt_id, attempt_id),
                )
                if selected is None:
                    raise ConversationHandoffChanged()
            native_id = identity[2]
            if identity[1] == "antigravity-cli" and selected is not None:
                selected_request, selected_attempt = selected
                original_native = await tx.fetch_one(
                    "SELECT native_inputs FROM client_submissions WHERE session_id=? AND request_id=?",
                    (session_id, selected_request),
                )
                observed_root = None
                if original_native is not None:
                    items = [decode_native_input(item) for item in json.loads(original_native[0])]
                    observed_root = next((
                        item.native_session_id for item in items if isinstance(item, AcpNativeInputEvidence)
                        and item.kind in {"start", "compact", "steer"} and item.input_id == selected_request
                        and item.attempt_id == selected_attempt and item.state in {"accepted", "unknown"}
                    ), None)
                native_id = observed_root or (identity[2] if selected == original else None)
    except OptionalReadBudgetExceeded:
        raise ConversationHandoffReadIncomplete() from None
    request, attempt = selected if selected is not None else (None, None)
    through_id, through_seq = messages[0] if messages else (0, -1)
    revision = hashlib.sha256(json.dumps([session_id, identity, messages, input_state, original, selected]).encode()).hexdigest()
    return HandoffSnapshot(
        ConversationHandoffSource(session_id=session_id, request_id=request, attempt_id=attempt, revision=revision),
        identity[0], identity[1], through_id, through_seq, len(messages), native_id,
    )


async def require_handoff_source(
    tx: Transaction, source: ConversationHandoffSource, user_id: str | None, working_dir: str,
) -> HandoffSnapshot:
    snapshot = await handoff_snapshot(tx, source.session_id, user_id, request_id=source.request_id, attempt_id=source.attempt_id)
    if snapshot is None or snapshot.source != source or snapshot.working_dir != working_dir:
        raise ConversationHandoffChanged()
    return snapshot


async def unconfirmed_handoff_writers(
    tx: Transaction, manager: SessionManagerBase, snapshot: HandoffSnapshot,
) -> bool:
    source_id = snapshot.source.session_id
    # A spent generation is installation evidence only if initialization
    # verified retirement. Standalone runs must prove each relevant exit.
    try:
        async with tx.optional_read(_HANDOFF_READ_SECONDS) as expired:
            cursor = await tx.execute(
                "SELECT DISTINCT execution_generation,execution_boot,process_group FROM client_submissions "
                "WHERE session_id=? AND execution_owner=request_id AND execution_generation IS NOT NULL "
                "AND (execution_generation!=? OR execution_state IN ('running','unknown') "
                "OR process_group IS NOT NULL OR delivery_state!='none')",
                (source_id, manager._dispatch_generation),
            )
            while writers := await cursor.fetchmany(32):
                for generation, boot, group in writers:
                    if expired():
                        raise OptionalReadBudgetExceeded()
                    if generation not in manager._retired_dispatch_generations and not process_group_exited(group, boot):
                        return True
    except OptionalReadBudgetExceeded:
        raise ConversationHandoffReadIncomplete() from None
    return manager.has_unretired_writer(source_id)


async def check_opening_handoff(
    tx: Transaction, manager: SessionManagerBase, session: Session, source: ConversationHandoffSource | None,
    *, human_opening: bool, executing_request: str | None = None,
) -> str:
    """Check the saved destination binding and the original writer in one transaction."""
    from .db.users import owner_is_available

    row = await tx.fetch_one(
        "SELECT fork_metadata FROM sessions WHERE id=? AND user_id IS ? AND working_dir=? AND archived=0",
        (session.id, session.user_id, session.working_dir),
    )
    if row is None or source is None or not human_opening:
        raise ConversationHandoffChanged()
    bound = conversation_handoff_source(row[0])
    if (bound is None or bound.session_id != source.session_id or source.session_id == session.id
            or not await owner_is_available(tx, session.user_id)):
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
    if executing_request is not None and (current is None or current[0] != executing_request):
        raise ConversationHandoffChanged()
    snapshot = await require_handoff_source(tx, source, session.user_id, session.working_dir)
    if await unconfirmed_handoff_writers(tx, manager, snapshot):
        raise ConversationHandoffNotRetired()
    return row[0]


async def build_handoff_draft(
    tx: Transaction, manager: SessionManagerBase, snapshot: HandoffSnapshot,
) -> ConversationHandoffDraft:
    source, backend = snapshot.source, snapshot.backend
    rows = await tx.fetch_all(
        f"SELECT {FACT_COLUMNS},m.tool_name,m.tool_use_id,m.is_error FROM messages m "
        "WHERE m.session_id=? AND m.seq IN (SELECT seq FROM messages WHERE session_id=? AND seq<=? ORDER BY seq DESC LIMIT ?) "
        "AND coalesce(length(CAST(m.content AS BLOB)),0)+coalesce(length(CAST(m.tool_input AS BLOB)),0)"
        "+coalesce(length(CAST(m.runtime_metadata AS BLOB)),0)+coalesce(length(CAST(m.tool_name AS BLOB)),0)"
        "+coalesce(length(CAST(m.tool_use_id AS BLOB)),0)<=? ORDER BY seq",
        (source.session_id, source.session_id, snapshot.through_seq, _DRAFT_RECORDS, _RECORD_BYTES),
    )
    omitted = max(0, min(snapshot.message_count, _DRAFT_RECORDS) - len(rows))
    if source.request_id and not any(row[6] == source.request_id for row in rows):
        selected = await tx.fetch_one(
            f"SELECT {FACT_COLUMNS},m.tool_name,m.tool_use_id,m.is_error FROM messages m "
            "WHERE m.session_id=? AND m.terminal_request_id=? "
            "AND coalesce(length(CAST(m.content AS BLOB)),0)+coalesce(length(CAST(m.tool_input AS BLOB)),0)"
            "+coalesce(length(CAST(m.runtime_metadata AS BLOB)),0)<=?",
            (source.session_id, source.request_id, _RECORD_BYTES),
        )
        if selected is not None:
            rows.insert(0, selected)
    base = f"/api/sessions/{quote(source.session_id, safe='')}"

    def link(seq: int) -> str:
        return f"[message {seq}]({base}/messages/{seq})"

    goal = None
    selected_goal = None
    terminals = []
    missing_decisions = []
    tools: list[dict[str, Any]] = []
    for row in rows:
        try:
            fact = runtime_fact_row(row[:7])
            if fact["type"] == "text" and fact["role"] == "user" and isinstance(fact["content"], str):
                context = (fact["tool_input"] or {}).get("request_context", {}) if isinstance(fact["tool_input"], dict) else {}
                if isinstance(context, dict) and context.get("source") in (None, "human"):
                    goal = fact
                    if source.request_id is not None and context.get("request_id") == source.request_id:
                        selected_goal = fact
            if fact["terminal_request_id"] is not None:
                terminals.append(fact)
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
    attempts = []
    unverified_history: list[str] | None = None
    limited = False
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
            attempts = await tx.fetch_all(
                "SELECT request_id,delivery_state,execution_state FROM client_submissions "
                "WHERE session_id=? AND (delivery_state='unknown' OR execution_state IN ('pending','running')) "
                "ORDER BY rowid DESC LIMIT 17", (source.session_id,),
            )
    except OptionalReadBudgetExceeded:
        limited = True
    if backend == "antigravity-cli" and snapshot.native_id:
        from .db.sessions import _read_acp_history_members

        try:
            async with tx.optional_read(_HANDOFF_READ_SECONDS) as expired:
                members = await _read_acp_history_members(tx, source.session_id, snapshot.native_id,
                                                          snapshot.through_seq, expired)
            if members is None:
                limited = True
            elif members:
                unverified_history = sorted(input_id for input_id, member in members.items()
                                            if member.retained and (member.installation is None
                                                                    or member.installation.state == "unknown"))
        except OptionalReadBudgetExceeded:
            limited = True
        except ValueError:
            raise RuntimeRecordError("invalid_acp_history_installation") from None
    retirement = "Writer retirement is checked again before sending."
    try:
        if await unconfirmed_handoff_writers(tx, manager, snapshot):
            retirement = "The original writer is still active or lacks verified retirement. Stop it and wait before sending."
    except ConversationHandoffReadIncomplete:
        retirement = "The read budget did not establish writer retirement. It is checked again before sending."
    tools_seen, files, unmatched = recorded_handoff_evidence(tools, backend, raw_openings)
    goal = selected_goal or goal
    if goal is None:
        goal_text = "No human goal was available in the captured window. Confirm the goal before continuing."
    else:
        text = goal["content"]
        excerpt = text[:2400] + (" … [excerpt]" if len(text) > 2400 else "")
        goal_text = f"Saved user goal from {link(goal['seq'])}:\n\n" + "\n".join(f"> {line}" for line in excerpt.splitlines())
    progress = "The selected request has no verified terminal in the captured window."
    effects = []
    for terminal in terminals:
        request_id = terminal["terminal_request_id"]
        try:
            parsed = None
            if has_versioned_record(terminal["type"], terminal["content"], terminal["runtime_metadata"]):
                parsed = inspect_runtime_terminal(terminal, backend)
                if parsed.invalid_reference:
                    raise RuntimeRecordError()
            outcome = parsed.outcome if parsed else inspect_legacy_turn_outcome(terminal["content"])
            if terminal["role"] != "system" or terminal["type"] != "result" or outcome.request_id != request_id:
                raise RuntimeRecordError()
            fields = terminal["tool_input"]
            context = fields.get("attempt_context") if isinstance(fields, dict) else None
            attempt = context.get("attempt_id") if isinstance(context, dict) else None
            if request_id == source.request_id and (source.attempt_id is None or attempt == source.attempt_id):
                progress = f"Saved outcome at {link(terminal['seq'])}: {outcome.status}."
                if outcome.recording_integrity != "complete":
                    progress += " The execution record is incomplete."
            exit = validate_acp_resume_exit_terminal(terminal, backend, parsed=parsed)
            if backend == "antigravity-cli":
                prefix = f"- Request `{request_id}`, attempt `{attempt or 'unknown'}` at {link(terminal['seq'])}: "
                if exit is None:
                    effects.append(prefix + "The saved terminal has no verified ACP exit. Writer retirement and effects require evidence.")
                elif not (exit.effects_settled and exit.observations_complete and outcome.recording_integrity == "complete"):
                    effects.append(prefix + "The saved attempt still has unresolved tool or child effects or missing observations.")
        except RuntimeRecordError:
            omitted += 1
    lines = [
        "# Continue this work",
        f"- Original [conversation {source.session_id}]({base}?view=browser)",
        f"- Original request `{source.request_id or 'unknown'}`, attempt `{source.attempt_id or 'unknown'}`",
        f"- Working directory `{snapshot.working_dir}`",
        f"- Source revision `{source.revision}`, through saved row {snapshot.through_id}",
        "", "## Goal", goal_text, "", "## Verified progress", progress,
        *(f"- {name[:160]}: {link(start)} → {link(end)}" for name, start, end in tools_seen[-16:]),
        "", "## Recorded file evidence",
        *(f"- `{path[:300]}` at {link(seq)}" for path, seq in sorted(set(files))[:16]),
        "" if files else "No verified file change was found in the captured window.",
        "", "## Unknown inputs and unresolved effects",
        *(f"- Request `{request}`: {state}, native delivery {delivery}." for request, delivery, state in attempts[:16]),
        *(f"- Request `{request}`: native history installation is unknown." for request in (unverified_history or [])[:16]),
        *([f"- Unpaired or ambiguous tool openings: {', '.join(link(seq) for seq in unmatched[-16:])}."] if unmatched else []),
        *effects,
        "External effects remain limited to saved evidence.", retirement,
        "", "## Continue after review",
        *(f"- Missing decision recorded at {link(seq)}: {body.rsplit('Missing decision:', 1)[-1].strip()[:600]}"
          for seq, body in missing_decisions[-6:]),
        "- Confirm the remaining goal and any missing inputs. Add the next action here before sending.",
        "- Recheck unresolved effects and current file contents before repeating an earlier operation.",
        "", "## Capture boundary",
        f"Based on at most the last {_DRAFT_RECORDS} saved message rows and the selected terminal, with {omitted} oversized or unreadable rows omitted.",
        "Tool and file evidence shows up to 16 entries per section. Live output, current file bytes, and provider-only effects are outside this capture.",
    ]
    if len(attempts) > 16:
        lines.append("Additional unresolved inputs are available in the original conversation.")
    if snapshot.message_count > _DRAFT_RECORDS:
        lines.append("Earlier saved messages and their possible effects are outside this capture.")
    if limited:
        lines.append("The read budget was reached. Some tool pairings or unresolved inputs could not be checked.")
    return ConversationHandoffDraft(source=source, working_dir=snapshot.working_dir, prompt="\n".join(lines),
                                    acp_history_unverified=unverified_history)
