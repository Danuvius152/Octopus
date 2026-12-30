"""Read-only publication checks against the candidate's current declarations.

This boundary owns full retained-layout inspection. It never initializes a
database, repairs projections, interprets an earlier format or reads secrets.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing, contextmanager
from itertools import groupby
from pathlib import Path
from typing import TYPE_CHECKING

from .account_baseline import persistent_database_file
from .agent_configuration import (
    AGENT_CONFIGURATION_FIELDS,
    AgentConfigurationError,
    decode_agent_configuration,
)
from .backend_metadata import BACKEND_CREDENTIAL_STYLES
from .sqlite_schema import definition, statements

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from .config import Settings


@contextmanager
def _reader(path: Path) -> Iterator[sqlite3.Connection]:
    if path.is_symlink() or not path.is_file():
        raise RuntimeError(f"Storage ledger is not a regular file: {path}")
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if [tuple(row) for row in db.execute("PRAGMA quick_check")] != [("ok",)]:
            raise RuntimeError(f"Storage integrity check failed: {path}")
        yield db
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise RuntimeError(f"Storage relationships are inconsistent: {path}")


def verify_main_layout_and_facts(
    db: sqlite3.Connection, *, after_layout: Callable[[sqlite3.Connection], None] | None = None,
) -> int:
    """Check the layout and retained facts common to full and account inspection."""
    from .db.schema import _SCHEMA, CURRENT_VERSION
    from .message_relations import verify_message_relations

    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version != CURRENT_VERSION:
        raise RuntimeError("Primary database does not match the current storage format")
    catalog = "SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT GLOB 'sqlite_*'"
    actual = {(kind, name): definition(kind, sql) for kind, name, sql in db.execute(catalog)}
    physical_columns = "SELECT name FROM pragma_table_xinfo(?) ORDER BY cid"
    with closing(sqlite3.connect(":memory:")) as reference:
        for statement in statements(_SCHEMA):
            reference.execute(statement)
        expected = {(kind, name): definition(kind, sql) for kind, name, sql in reference.execute(catalog)}
        # Metadata scans depend on the relation fields preceding the bodies.
        ordered_layouts_match = all(
            [row[0] for row in db.execute(physical_columns, (table,))]
            == [row[0] for row in reference.execute(physical_columns, (table,))]
            for table in ("bg_tasks", "messages")
        )
    if actual != expected or not ordered_layouts_match:
        raise RuntimeError("Primary database does not have the complete current structure")
    # Archive membership is meaningful only on the exact layout. Reject
    # excluded history before collecting any per-session verification state.
    if after_layout is not None:
        after_layout(db)
    _verify_fork_facts(db)
    verify_message_relations(db)
    _verify_main_facts(db)
    _verify_acp_group_terminals(db)
    for (identity,) in db.execute("SELECT external_account_id FROM connector_installations WHERE kind='github'"):
        if not isinstance(identity, str) or re.fullmatch(r"[1-9][0-9]*", identity) is None:
            raise RuntimeError("Primary database contains an invalid current GitHub identity")
    return version


@contextmanager
def _configuration_text(db: sqlite3.Connection) -> Iterator[None]:
    # Keep undecodable TEXT distinguishable from valid text and BLOBs. SQLite's
    # default decoding exception can include the stored value.
    original = db.text_factory
    db.text_factory = lambda raw: raw.decode("utf-8", errors="surrogateescape")
    try:
        yield
    finally:
        db.text_factory = original


def verify_agent_configurations(db: sqlite3.Connection, *, user_id: str | None = None) -> None:
    columns = ", ".join(AGENT_CONFIGURATION_FIELDS)
    query = f"SELECT id, {columns} FROM agents"
    where, parameters = ("", ()) if user_id is None else (" WHERE user_id=?", (user_id,))
    with _configuration_text(db):
        for agent_id, *values in db.execute(query + where, parameters):
            try:
                decode_agent_configuration(agent_id, dict(zip(AGENT_CONFIGURATION_FIELDS, values, strict=True)))
            except AgentConfigurationError as error:
                raise RuntimeError(str(error)) from None


def verify_main(db: sqlite3.Connection) -> int:
    """Verify the actual full primary database before publication or restore."""
    from .conversation_handoff import (
        ConversationHandoffChanged,
        conversation_handoff_source,
    )

    version = verify_main_layout_and_facts(db)
    verify_agent_configurations(db)
    _verify_compact_results(db)
    _verify_runtime_records(db)
    _verify_acp_forms(db)
    _verify_acp_resume_exits(db)
    verify_acp_history_installations(db)
    origins = {"user", "schedule", "wiki", "delegation", "fork", "application", "app"}
    with _configuration_text(db):
        for session_id, backend, origin, metadata in db.execute("SELECT id, backend, origin, fork_metadata FROM sessions"):
            if backend not in BACKEND_CREDENTIAL_STYLES:
                raise RuntimeError(f"Session {session_id}: invalid backend")
            if origin not in origins:
                raise RuntimeError(f"Session {session_id}: invalid origin")
            try:
                binding = conversation_handoff_source(metadata)
            except ConversationHandoffChanged:
                raise RuntimeError(f"Session {session_id}: invalid conversation handoff binding") from None
            if binding is not None and binding.session_id == session_id:
                raise RuntimeError(f"Session {session_id}: invalid conversation handoff binding")
    return version


_INVALID_VERSIONED_RECORD = "Primary database contains an invalid versioned runtime record"


def _verify_runtime_records(db: sqlite3.Connection) -> None:
    from .runtime_record_reads import (
        FACT_COLUMNS,
        RuntimeHistory,
        decode_terminal_input,
        has_native_response_evidence,
        inspect_runtime_fact,
        is_versioned_fact_row,
        runtime_fact_row,
        validate_native_response_terminal,
    )
    from .runtime_records import REQUIRED_VERSIONED_MESSAGE_TYPES

    try:
        required_types = ",".join("?" for _ in REQUIRED_VERSIONED_MESSAGE_TYPES)
        rows = db.execute(f"""
            SELECT m.session_id, s.backend, {FACT_COLUMNS}, m.tool_name, m.is_error
            FROM messages m JOIN sessions s ON s.id=m.session_id
            WHERE m.type = 'result' OR m.type IN ({required_types}) OR m.runtime_metadata IS NOT NULL
            ORDER BY m.session_id,m.seq
        """, REQUIRED_VERSIONED_MESSAGE_TYPES)
        for (_, backend), retained in groupby(rows, key=lambda row: (row[0], row[1])):
            history = RuntimeHistory()
            for raw in retained:
                row = raw[2:-2]
                if is_versioned_fact_row(row):
                    history.add(inspect_runtime_fact({
                        **runtime_fact_row(row), "tool_name": raw[-2],
                        "is_error": None if raw[-1] is None else bool(raw[-1]),
                    }, backend))
                elif row[2] == "result" and has_native_response_evidence(decode_terminal_input(row[5])):
                    validate_native_response_terminal(runtime_fact_row(row), backend)
            history.check(history.facts.values())
    except (ValueError, TypeError):
        raise RuntimeError(_INVALID_VERSIONED_RECORD) from None


def verify_acp_history_installations(db: sqlite3.Connection) -> None:
    """Verify original installation bindings and the display-only history copies."""
    from .runtime_record_reads import _runtime_json, decode_acp_history_observation
    from .submission_models import (
        AcpNativeInputEvidence,
        decode_native_input,
        read_acp_history_installation,
        require_acp_history_opening,
    )

    try:
        for session, owner, payload, native in db.execute(
            "SELECT i.session_id,i.execution_owner,i.payload,i.native_inputs FROM client_submissions i "
            "JOIN sessions s ON s.id=i.session_id WHERE s.backend='antigravity-cli' AND i.payload IS NOT NULL"
        ):
            submitted = _runtime_json(payload)
            if "acp_history_unverified" in submitted:
                report = submitted["acp_history_unverified"]
                if (submitted.get("source") != "handoff" or not isinstance(report, list)
                        or not all(isinstance(input_id, str) and input_id for input_id in report)
                        or report != sorted(set(report))):
                    raise ValueError("Invalid ACP handoff history report")
            if "acp_history_installation" not in submitted:
                continue
            entries = [decode_native_input(item) for item in _runtime_json(native)]
            installation = read_acp_history_installation(payload, entries)
            assert installation is not None
            member = next((item for item in entries if isinstance(item, AcpNativeInputEvidence)
                           and installation.matches(item)), None)
            original = db.execute(
                "SELECT native_inputs FROM client_submissions "
                "WHERE session_id=? AND request_id=? AND execution_owner=request_id",
                (session, installation.owner_request_id),
            ).fetchone()
            if member is None or original is None:
                raise ValueError("ACP history installation has no original input")
            require_acp_history_opening(installation, member, [decode_native_input(item) for item in _runtime_json(original[0])])
            if installation.state == "confirmed" and owner != installation.owner_request_id:
                raise ValueError("ACP history confirmation changed its execution owner")

        for backend, raw in db.execute(
            "SELECT s.backend,CAST(m.tool_input AS BLOB) FROM messages m JOIN sessions s ON s.id=m.session_id "
            "WHERE m.role='user' AND m.type='text' AND m.tool_input IS NOT NULL"
        ):
            decode_acp_history_observation(raw, backend or "")
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise RuntimeError("Primary database contains invalid ACP history installation evidence") from None


def _verify_acp_group_terminals(db: sqlite3.Connection) -> None:
    from .runtime_record_reads import (
        ACP_GROUP_SUBMISSIONS_SQL,
        FACT_COLUMNS,
        AcpGroupEvidence,
        acp_group_failure,
        acp_group_input_issue,
        acp_group_message_evidence_query,
        inspect_runtime_terminal,
        runtime_fact_row,
    )

    try:
        rows = db.execute(f"""
            SELECT m.session_id,{FACT_COLUMNS},
              (CASE WHEN json_valid(m.content) THEN
                (json_type(m.content,'$.final_answer.version') IS NOT NULL
                AND json_extract(m.content,'$.final_answer.source.kind')='acp'
                AND (json_type(m.content,'$.final_answer.source.connection_generation')='text'
                    OR CASE WHEN json_valid(m.tool_input) THEN
                        json_type(m.tool_input,'$.acp_input_group.steer_writes')='object'
                        OR EXISTS (SELECT 1 FROM json_each(m.tool_input,'$.acp_resume_exit.steer_writes')) END))
                OR (json_extract(m.content,'$.status')='failed'
                    AND COALESCE(json_extract(m.content,'$.operation'),'message')='message'
                    AND json_extract(m.content,'$.final_answer') IS NULL
                    AND CASE WHEN json_valid(m.runtime_metadata) THEN
                        json_type(m.runtime_metadata,'$.record.version') IS NOT NULL
                        AND json_extract(m.runtime_metadata,'$.record.source.kind')='acp'
                        AND json_type(m.runtime_metadata,'$.record.source.connection_generation')='text' END)
              END OR CASE WHEN m.terminal_request_id IS NOT NULL AND json_valid(m.tool_input) THEN
                  json_type(m.tool_input,'$.imported_acp_answer_group')='true'
                  OR (json_type(m.tool_input,'$.acp_group_opening.version')='integer'
                      AND json_extract(m.tool_input,'$.acp_group_opening.version')=1
                      AND json_type(m.tool_input,'$.acp_group_opening.owner_session_id') IS NOT NULL)
                  OR (json_type(m.tool_input,'$.acp_answer_group.version')='integer'
                      AND json_extract(m.tool_input,'$.acp_answer_group.version')=1
                      AND json_type(m.tool_input,'$.acp_answer_group.owner_session_id') IS NOT NULL)
              END) AS declared_group
            FROM messages m JOIN sessions s ON s.id=m.session_id
            WHERE m.type='result' AND s.backend='antigravity-cli'
              AND (declared_group OR CASE WHEN json_valid(m.content) THEN
                  json_type(m.content,'$.final_answer.version') IS NOT NULL
                  AND json_extract(m.content,'$.final_answer.source.kind')='acp'
                  AND json_type(m.content,'$.final_answer.source.input_group_id')='text' END)
            ORDER BY m.session_id,m.seq
        """)
        for session_id, retained in groupby(rows, key=lambda row: row[0]):
            terminals = []
            for row in retained:
                # A lone reference is also checked for surviving group evidence.
                # Until that evidence exists, a malformed reference is a record error.
                try:
                    terminal = inspect_runtime_terminal(runtime_fact_row(row[1:-1]), "antigravity-cli")
                    if terminal.invalid_reference or not terminal.needs_acp_input_check:
                        raise ValueError("Invalid group terminal")
                except (KeyError, ValueError, TypeError, RecursionError):
                    if row[-1]:
                        raise
                    raise RuntimeError(_INVALID_VERSIONED_RECORD) from None
                terminals.append(terminal)
            evidence = AcpGroupEvidence(
                db.execute(*acp_group_message_evidence_query(session_id, terminals[-1].fact.seq)),
                db.execute(ACP_GROUP_SUBMISSIONS_SQL, (session_id,)),
            )
            for terminal in terminals:
                if (issue := acp_group_input_issue(terminal, session_id, evidence)) is not None:
                    if issue == "opening" and acp_group_failure(terminal):
                        raise RuntimeError("Primary database contains an invalid ACP group opening for a failed result")
                    raise ValueError("Invalid group opening or member")
    except (KeyError, ValueError, TypeError, RecursionError):
        raise RuntimeError("Primary database contains an invalid ACP group answer opening or member") from None


def _verify_acp_forms(db: sqlite3.Connection) -> None:
    from .acp_form import SavedAcpFormBindings
    from .runtime_record_reads import validate_typed_transcript_json

    try:
        rows = db.execute("""
            WITH form_openers AS MATERIALIZED (
                SELECT id,session_id,tool_use_id FROM messages
                WHERE type='question_request' AND CASE WHEN json_valid(tool_input) THEN
                    json_extract(tool_input,'$.native_question.kind')='acp_form' OR (
                        json_type(tool_input,'$.form.version') IS NOT NULL AND
                        json_type(tool_input,'$.form.requested_schema') IS NOT NULL) END
            ), form_question_ids AS MATERIALIZED (
                SELECT DISTINCT session_id,tool_use_id FROM form_openers
            )
            SELECT m.session_id,s.backend,m.type,m.tool_use_id,m.tool_input,m.terminal_request_id,
                (SELECT q.tool_input FROM messages q
                    WHERE q.session_id=m.session_id AND q.type='question_request'
                        AND q.tool_use_id=m.tool_use_id AND q.seq<m.seq ORDER BY q.seq DESC LIMIT 1)
            FROM messages m JOIN sessions s ON s.id=m.session_id
            LEFT JOIN form_openers opener ON opener.id=m.id
            LEFT JOIN form_question_ids form ON
                m.session_id=form.session_id AND (
                    (m.type IN ('question_request','question_answer','question_closed') AND m.tool_use_id=form.tool_use_id)
                    OR (m.type IN ('question_answer','question_closed') AND CASE WHEN json_valid(m.tool_input) THEN
                        json_extract(m.tool_input,'$.question_resolution.question_id')=form.tool_use_id END)
                )
            WHERE opener.id IS NOT NULL OR form.tool_use_id IS NOT NULL
                OR CASE WHEN json_valid(m.tool_input) THEN
                    (m.type IN ('question_answer','question_closed') AND
                        json_extract(m.tool_input,'$.question_resolution.form_answer.kind')='acp_form') OR
                    (m.type='result' AND json_type(m.tool_input,'$.native_response_evidence.version') IS NOT NULL) END
            ORDER BY m.session_id,m.seq
        """)
        for (_, backend), retained in groupby(rows, key=lambda row: (row[0], row[1])):
            forms = SavedAcpFormBindings(backend)
            for _, _, kind, question_id, raw, request_id, original in retained:
                if raw is not None:
                    validate_typed_transcript_json(raw.encode())
                details = json.loads(raw) if raw is not None else {}
                forms.observe(kind, question_id, details, request_id=request_id,
                              original=json.loads(original) if original is not None else None)
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise RuntimeError("Primary database contains an invalid ACP form record") from None


def _verify_acp_resume_exits(db: sqlite3.Connection) -> None:
    from .runtime_record_reads import (
        ACP_EXIT_JOIN_INPUTS,
        ACP_GROUP_SUBMISSIONS_SQL,
        FACT_COLUMNS,
        AcpGroupEvidence,
        AcpGroupScope,
        RuntimeRecordError,
        acp_exit_steer_groups,
        acp_group_message_evidence_query,
        claims_acp_input_group,
        claims_acp_resume_exit,
        decode_copied_result_input,
        decode_terminal_input,
        read_acp_input_group,
        runtime_fact_row,
        validate_acp_exit_group,
        validate_acp_input_group_members,
        validate_acp_input_group_opening,
        validate_acp_resume_exit_terminal,
    )

    try:
        indexed_session = None
        rows = db.execute(f"""
            WITH acp_steers AS MATERIALIZED ({acp_exit_steer_groups()})
            SELECT m.session_id,s.backend,opening.execution_owner,opening.native_inputs,steers.inputs,{FACT_COLUMNS}
            FROM messages m JOIN sessions s ON s.id=m.session_id
            {ACP_EXIT_JOIN_INPUTS}
            WHERE CASE WHEN json_valid(m.tool_input) THEN
                (json_type(m.tool_input,'$.acp_resume_exit') IS NOT NULL
                    OR json_type(m.tool_input,'$.acp_input_group') IS NOT NULL)
                AND (m.terminal_request_id IS NOT NULL OR m.type='result') END
            ORDER BY m.session_id,m.seq DESC
        """, {"bounded": 0})
        for session_id, backend, execution_owner, opening, steers, *raw in rows:
            _, _, kind, _, _, inputs, request_id = raw
            fields = decode_terminal_input(inputs, terminal_request_id=request_id)
            if not (claims_acp_resume_exit(kind, request_id, fields)
                    or claims_acp_input_group(kind, request_id, fields)):
                continue
            terminal = runtime_fact_row(raw)
            proof = validate_acp_resume_exit_terminal(terminal, backend)
            group = read_acp_input_group(terminal, backend)
            if group is not None:
                if group.owner_session_id == session_id:
                    validate_acp_input_group_opening(group, terminal, opening, execution_owner=execution_owner)
                    validate_acp_input_group_members(group, proof, terminal, opening, steers)
                    # Descending sequence makes the first original group's
                    # prefix sufficient for every earlier one in this session.
                    if indexed_session != session_id:
                        evidence = AcpGroupEvidence(
                            db.execute(*acp_group_message_evidence_query(session_id, terminal["seq"])),
                            db.execute(ACP_GROUP_SUBMISSIONS_SQL, (session_id,)),
                        )
                        indexed_session = session_id
                    if evidence.original_group_issue(AcpGroupScope.from_input_group(terminal, group)) is not None:
                        raise RuntimeRecordError()
                elif opening is not None or steers is not None:
                    raise RuntimeRecordError()
                elif terminal["tool_input"].get("imported_acp_input_group") is not True:
                    candidates = db.execute("""
                        SELECT json_extract(tool_input,'$.copied_input') FROM messages
                        WHERE session_id=? AND seq<? AND role='user' AND type='text'
                          AND CASE WHEN json_valid(tool_input) THEN
                              json_extract(tool_input,'$.request_context.request_id')=? END
                    """, (session_id, terminal["seq"], request_id)).fetchall()
                    if len(candidates) != 1 or candidates[0][0] is None:
                        raise RuntimeRecordError()
                    copied = decode_copied_result_input(candidates[0][0], request_id)
                    if copied is None or copied.get("source_session_id") != group.owner_session_id:
                        raise RuntimeRecordError()
                    validate_acp_input_group_opening(group, terminal, json.dumps(copied.get("native_inputs")),
                                                     execution_owner=copied.get("execution_owner"))
                continue
            if proof is None:
                raise ValueError("ACP exit has no matching original input")
            if opening is None and steers is None and proof.owner_session_id != session_id:
                # Older message exits can still be identified by their original
                # input carrier. Imports strip it and forks mark it as copied.
                carrier = db.execute("""
                    SELECT 1 FROM messages
                    WHERE session_id=? AND seq<? AND role='user' AND type='text'
                      AND CASE WHEN json_valid(tool_input) THEN
                          json_extract(tool_input,'$.request_context.request_id')=?
                          AND json_type(tool_input,'$.copied_input') IS NULL END
                    LIMIT 1
                """, (session_id, terminal["seq"], request_id)).fetchone()
                if carrier is None:
                    continue
            validate_acp_exit_group(proof, terminal, session_id, opening, steers)
    except (KeyError, ValueError, TypeError):
        raise RuntimeError("Primary database contains invalid ACP resume exit evidence") from None


def _verify_schedule_facts(db: sqlite3.Connection) -> None:
    from .db.schedules import periodic_schedule_delivery_id
    from .session_operations import decode_payload, source_submission_client_id

    if db.execute("""SELECT 1 FROM schedules WHERE CASE last_run_outcome
        WHEN 'legacy/unknown' THEN last_completed_fire_id IS NOT NULL OR last_completed_at IS NOT NULL
            OR last_run_reason IS NOT NULL OR (last_fired_at IS NULL AND last_run_session_id IS NULL)
        ELSE CASE WHEN last_run_outcome IS NULL THEN last_completed_fire_id IS NOT NULL OR last_fired_at IS NOT NULL
            OR last_completed_at IS NOT NULL OR last_run_session_id IS NOT NULL OR last_run_reason IS NOT NULL
        ELSE last_run_outcome NOT IN ('success','failed','interrupted','withdrawn','cancelled_before_start')
            OR last_completed_fire_id IS NULL OR last_fired_at IS NULL OR last_run_session_id IS NULL END
        END LIMIT 1""").fetchone():
        raise RuntimeError("Primary database contains an invalid schedule run snapshot")

    active = db.execute("""SELECT s.id,s.active_fire_id,s.active_request_id,i.client_id,i.payload,i.receipt,i.execution_owner,
            u.id IS NOT NULL AND target.agent_id IS a.id AND target.user_id IS u.id
        FROM schedules s LEFT JOIN agents a ON a.id=s.agent_id
        LEFT JOIN users u ON u.id=a.user_id
        LEFT JOIN sessions target ON target.id=s.active_session_id
        LEFT JOIN client_submissions i
          ON i.session_id=s.active_session_id AND i.request_id=s.active_request_id
        WHERE s.active_fire_id IS NOT NULL""")
    try:
        for schedule, fire, request, client, payload, receipt, owner, matches_scope in active:
            delivery = periodic_schedule_delivery_id(schedule, fire)
            if (not matches_scope or client != source_submission_client_id("schedule", delivery) or owner not in {None, request}
                    or json.loads(receipt)["accepted"] is not True):
                raise ValueError("Schedule fire and receipt differ")
            submitted = decode_payload(json.loads(payload))
            if (submitted.get("source") != "schedule" or submitted.get("delivery_id") != delivery
                    or submitted["operation"]["kind"] != "message"):
                raise ValueError("Schedule fire and input differ")
    except (KeyError, ValueError, TypeError, AttributeError):
        raise RuntimeError("Primary database contains an active schedule fire without its original admission") from None


def _verify_fork_facts(db: sqlite3.Connection) -> None:
    from .db.schema import FORK_CHECKS, MOVED_FORK_FIELDS

    invalid = " OR ".join(f"({rule}) IS NOT TRUE" for rule in FORK_CHECKS)
    if db.execute(f"SELECT 1 FROM sessions WHERE {invalid} LIMIT 1").fetchone():
        raise RuntimeError("Primary database contains inconsistent fork facts")
    # JSON paths can miss escaped keys and choose a different duplicate from
    # the runtime decoder. Inspect the decoded object keys before publication.
    keys = ",".join("?" for _ in MOVED_FORK_FIELDS)
    if db.execute(f"""
            SELECT 1 FROM sessions WHERE
              (fork_metadata IS NOT NULL AND EXISTS (
                  SELECT key FROM json_each(fork_metadata) GROUP BY key
                  HAVING count(*)>1 OR key IN ({keys})))
              OR (fork_revert_record IS NOT NULL AND EXISTS (
                  SELECT key FROM json_each(fork_revert_record) GROUP BY key HAVING count(*)>1))
            LIMIT 1""", MOVED_FORK_FIELDS).fetchone():
        raise RuntimeError("Primary database contains ambiguous fork metadata")


def _verify_main_facts(db: sqlite3.Connection) -> None:
    """Check retained facts shared by publication and account inspection."""
    from pydantic import ValidationError

    from .agent_memory import valid_private_agent_identity
    from .context_models import ContextState
    from .db.client_submissions import (
        TICKET_ACCEPTANCE_EVIDENCE,
        verify_ticket_acceptance_evidence,
    )
    from .db.delegation_evidence import verify_delegation_admissions
    from .delegation_records import PersistedRound
    from .fork_helpers import decode_ignored_baseline
    from .session_operations import (
        HANDOFF_ADMISSION_CLOSED,
        TicketExecutionBinding,
        decode_payload,
        source_submission_client_id,
    )
    from .submission_models import (
        NATIVE_INPUT_BACKENDS,
        AcpNativeInputEvidence,
        CodexNativeInputEvidence,
        decode_native_input,
        native_input_allows_requeue,
    )

    for (backend,) in db.execute("SELECT DISTINCT backend FROM backend_credentials"):
        if backend not in BACKEND_CREDENTIAL_STYLES or BACKEND_CREDENTIAL_STYLES[backend] == "host_native":
            raise RuntimeError("Primary database contains a credential for an invalid or host-login backend")
    for table in ("agents", "sessions"):
        for (backend,) in db.execute(f"SELECT DISTINCT backend FROM {table} WHERE credential_id IS NOT NULL"):
            if BACKEND_CREDENTIAL_STYLES.get(backend) == "host_native":
                raise RuntimeError(f"Primary database contains a stored credential binding for a host-login backend in {table}")

    invalid = db.execute("""SELECT 1 FROM schedules WHERE wiki_mode NOT IN ('auto','read','maintain')
        UNION ALL SELECT 1 FROM client_submissions
        WHERE execution_state NOT IN ('pending','running','done','withdrawn','unknown')
          OR reason_code='legacy_rejected'
          OR CASE WHEN json_valid(payload) THEN json_extract(payload,'$.wiki_mode')='off'
              OR json_extract(payload,'$.operation.wiki_mode')='off' ELSE 0 END
        LIMIT 1""").fetchone()
    if invalid:
        raise RuntimeError("Primary database contains inputs outside the current contract")
    if db.execute("""SELECT 1 FROM client_submissions WHERE reason_code=? AND (
          payload IS NOT NULL OR payload_sha256!='' OR execution_state!='withdrawn' OR delivery_state!='none'
          OR execution_owner IS NOT NULL OR execution_generation IS NOT NULL OR process_group IS NOT NULL
          OR json_array_length(native_inputs)!=0 OR recovery_of IS NOT NULL
          OR CASE WHEN json_valid(receipt) THEN json_type(receipt,'$.accepted') IS NOT 'false'
                  OR json_extract(receipt,'$.code') IS NOT ? ELSE 1 END) LIMIT 1""",
          (HANDOFF_ADMISSION_CLOSED, HANDOFF_ADMISSION_CLOSED)).fetchone():
        raise RuntimeError("Primary database contains an invalid closed handoff admission")
    _verify_schedule_facts(db)
    if db.execute("SELECT 1 FROM agents WHERE typeof(context_settings_revision)!='integer' OR context_settings_revision<0 LIMIT 1").fetchone():
        raise RuntimeError("Primary database contains an invalid context settings revision")
    pending_deletions = db.execute("""
        SELECT a.id, a.user_id, a.deletion_pending, a.archived, a.is_system,
               EXISTS(SELECT 1 FROM users WHERE id=a.user_id),
               EXISTS(SELECT 1 FROM sessions WHERE agent_id=a.id)
        FROM agents a WHERE a.deletion_pending IS NOT 0
    """)
    for agent_id, user_id, pending, archived, protected, has_owner, has_sessions in pending_deletions:
        if (pending != 1 or archived != 1 or protected != 0 or not has_owner or has_sessions
                or not valid_private_agent_identity(agent_id, user_id)):
            raise RuntimeError("Primary database contains an invalid Agent deletion responsibility")
    try:
        for (raw,) in db.execute("SELECT git_ignored_baseline FROM messages WHERE git_ignored_baseline IS NOT NULL"):
            decode_ignored_baseline(raw)
    except (ValueError, TypeError):
        raise RuntimeError("Primary database contains an invalid ignored-path baseline") from None
    try:
        for (raw,) in db.execute("SELECT context_state FROM sessions WHERE context_state IS NOT NULL"):
            ContextState.model_validate_json(raw)
    except (ValueError, TypeError):
        raise RuntimeError("Primary database contains an invalid current context snapshot") from None
    try:
        for row in db.execute("SELECT delegation_state FROM sessions WHERE delegation_state IS NOT NULL"):
            PersistedRound.model_validate_json(row[0])
    except ValidationError:
        raise RuntimeError("Primary database contains an invalid current delegation snapshot") from None
    try:
        ordered_inputs: set[tuple[str, str, int]] = set()
        acp_rpcs: set[tuple[TicketExecutionBinding, str]] = set()
        previous_session = None
        for session, client_id, request_id, raw, payload, execution, backend, owner, carrier_inputs in db.execute(
            "SELECT i.session_id,i.client_id,i.request_id,i.native_inputs,i.payload,i.execution_state,s.backend,"
            "i.execution_owner,carrier.native_inputs "
            "FROM client_submissions i JOIN sessions s ON s.id=i.session_id "
            "LEFT JOIN client_submissions carrier ON carrier.session_id=i.session_id "
            "AND carrier.request_id=i.execution_owner AND i.execution_owner<>i.request_id "
            "AND CASE WHEN json_valid(i.payload) THEN json_type(i.payload,'$.return_attempt_id')='text' END "
            "ORDER BY i.session_id"
        ):
            if session != previous_session:
                ordered_inputs.clear()
                acp_rpcs.clear()
                previous_session = session
            entries = [decode_native_input(item) for item in json.loads(raw)]
            if (any(item.input_id != request_id or NATIVE_INPUT_BACKENDS[item.transport] != backend for item in entries)
                    or len({item.attempt_id for item in entries}) != len(entries)):
                raise ValueError("Native evidence belongs to a different input or backend, or repeats an attempt")
            for item in entries:
                if isinstance(item, AcpNativeInputEvidence):
                    if (slot := item.ordered_slot) is not None:
                        if slot in ordered_inputs:
                            raise ValueError("ACP inputs repeat an original execution write order")
                        ordered_inputs.add(slot)
                    if item.rpc_id is not None and (binding := item.ticket_execution) is not None:
                        rpc = (binding, item.rpc_id)
                        if rpc in acp_rpcs:
                            raise ValueError("ACP inputs repeat an RPC in the original execution")
                        acp_rpcs.add(rpc)
            submitted = decode_payload(json.loads(payload)) if payload is not None else {}
            source = submitted.get("source")
            if source in ("bg", "delegation"):
                return_attempt = submitted.get("return_attempt_id")
                steers = [item for item in entries if item.kind == "steer"]
                if return_attempt or steers:
                    delivery_id = submitted.get("delivery_id")
                    if not isinstance(delivery_id, str) or client_id != source_submission_client_id(source, delivery_id):
                        raise ValueError("Managed return steer does not resolve to its original source receipt")
                for steer in steers:
                    if steer.attempt_id != return_attempt:
                        raise ValueError("Managed return steer does not belong to its original attempt")
                    if owner in (None, request_id):
                        if not native_input_allows_requeue(steer):
                            raise ValueError("Possibly delivered managed steer has no original carrier")
                        # A confirmed unsent steer may keep its evidence after
                        # requeue and a later independent start.
                        continue
                    opening = next((item for raw_opening in json.loads(carrier_inputs or "[]")
                                    if (item := decode_native_input(raw_opening)).attempt_id == return_attempt), None)
                    if opening is None or opening.kind != "start" or opening.input_id != owner:
                        raise ValueError("Managed return carrier does not own the original attempt")
                    if isinstance(steer, CodexNativeInputEvidence) and (
                        not isinstance(opening, CodexNativeInputEvidence)
                        or opening.state != "accepted"
                        or (steer.connection_generation, steer.thread_id, steer.target_turn_id)
                        != (opening.connection_generation, opening.thread_id, opening.turn_id)
                    ):
                        raise ValueError("Managed Codex steer does not target its original root")
                    if isinstance(steer, AcpNativeInputEvidence) and (
                        not isinstance(opening, AcpNativeInputEvidence)
                        or opening.state not in {"unknown", "accepted"}
                        or steer.ticket_execution != opening.ticket_execution
                        or (steer.state != "not_sent" and steer.write_order is None)
                    ):
                        raise ValueError("Managed ACP steer does not target its original carrier")
            operation = submitted.get("operation")
            if operation is not None and operation["kind"] == "compact":
                if any(item.kind != "compact" for item in entries):
                    raise ValueError("Compaction contains ordinary message evidence")
                if execution == "withdrawn" and any(item.state in {"accepted", "unknown"} for item in entries):
                    raise ValueError("A possibly executed compaction cannot be withdrawn")
        verify_delegation_admissions(db)
    except (ValueError, TypeError, KeyError):
        raise RuntimeError("Primary database contains invalid current native input evidence") from None
    verify_ticket_acceptance_evidence(db.execute(TICKET_ACCEPTANCE_EVIDENCE, (None, None)))
    _verify_ticket_intents(db)


def _verify_ticket_intents(db: sqlite3.Connection) -> None:
    from .execution_inputs import confirmed_handoff_opening, saved_context
    from .knowledge import RequestRef
    from .models import TurnOutcome
    from .session_operations import (
        HandoffIntent,
        TicketInstructionIntent,
        TicketSupplementReceipt,
        adopted_ticket_batch,
        decode_payload,
        handoff_start,
    )
    from .submission_models import AcpNativeInputEvidence, bound_execution_input

    def stored_input(session_id: str, request_id: str) -> dict:
        row = db.execute(
            "SELECT i.payload,i.native_inputs,i.execution_state,i.delivery_state,i.rowid,i.execution_owner,"
            "m.type,m.content,m.tool_input -> '$.ticket_supplement_receipt',"
            "json_extract(m.tool_input,'$.attempt_context.request_id'),json_extract(m.tool_input,'$.attempt_context.attempt_id') "
            "FROM client_submissions i LEFT JOIN messages m ON m.session_id=i.session_id AND m.terminal_request_id=i.request_id "
            "WHERE i.session_id=? AND i.request_id=?", (session_id, request_id),
        ).fetchone()
        if row is None:
            raise ValueError("Missing ticket input")
        raw, native, state, delivery, rowid, owner, terminal_type, terminal, receipt, attempt_request_id, attempt_id = row
        return {"request_id": request_id, "payload": decode_payload(json.loads(raw)), "native_inputs": json.loads(native),
                "state": state, "delivery": delivery, "rowid": rowid, "owner": owner,
                "terminal": json.loads(terminal) if terminal else None, "terminal_type": terminal_type,
                "terminal_attempt": (attempt_request_id, attempt_id),
                "receipt": TicketSupplementReceipt.model_validate_json(receipt) if receipt is not None else None}

    def verify_ticket_terminal(message_type: str, content: object, request_id: str | None,
                               attempt: tuple[str | None, str | None], settled_attempt_id: str | None) -> TurnOutcome:
        outcome = TurnOutcome.model_validate(content)
        if (message_type != "result" or request_id is None or settled_attempt_id is None
                or outcome.request_id != request_id or attempt != (request_id, settled_attempt_id)
                or outcome.operation != "message" or not {"kind", "operation"} <= outcome.model_fields_set):
            raise ValueError("Ticket terminal must be an explicit message outcome bound to its request and attempt")
        return outcome

    def matching_acp_input(row: dict, binding, kind: str) -> dict:
        for state in ("accepted", "rejected", "unknown"):
            if evidence := bound_execution_input(row, binding, kind, state):
                return evidence
        raise ValueError("Missing bound ACP input")

    try:
        for session_id, request_id, backend, client_id, user_id in db.execute(
            "SELECT i.session_id,i.request_id,s.backend,i.client_id,s.user_id FROM client_submissions i JOIN sessions s ON s.id=i.session_id "
            "WHERE json_extract(i.payload,'$.handoff_intent') IS NOT NULL OR json_extract(i.payload,'$.handoff_start') IS NOT NULL "
            "OR json_extract(i.payload,'$.ticket_instruction_intent') IS NOT NULL OR json_extract(i.payload,'$.return_handoff_parent') IS NOT NULL "
            "OR json_extract(i.payload,'$.settled_ticket_limit_instruction_id') IS NOT NULL",
        ):
            row = stored_input(session_id, request_id)
            payload = row["payload"]
            if backend != "antigravity-cli":
                raise ValueError("ACP ticket evidence belongs to a different backend")
            if receipt := handoff_start(payload):
                evidence = matching_acp_input(row, receipt, "start")
                states = {item["state"] for item in row["native_inputs"]}
                delivery = "unknown" if "unknown" in states else "confirmed" if "accepted" in states else "none"
                fresh_id = evidence["thread_id"] if evidence["state"] == "accepted" else None
                if (receipt.request_id != request_id or client_id != f"handoff:{receipt.handoff_id}"
                        or row["owner"] != request_id
                        or receipt.rpc_id != evidence["rpc_id"]
                        or row["delivery"] != delivery or payload.get("fresh_native_id") != fresh_id):
                    raise ValueError("Ticket receipt does not match the ACP opening")
            if raw_intent := payload.get("handoff_intent"):
                intent = HandoffIntent.model_validate(raw_intent)
                batch = stored_input(session_id, intent.batch_id)
                parent = stored_input(session_id, intent.source.request_id)
                context = saved_context(session_id, row)
                verified = intent.state in {"validated", "activated"}
                if (context is None or context.origin != RequestRef(session_id, intent.batch_id, user_id)
                        or batch["payload"].get("ticket_batch") not in {"registered", "finishing", "stopped"}
                        or verified and (parent["terminal"] or {}).get("status") != "success"
                        or intent.state == "pending_validation" and row["state"] != "pending"):
                    raise ValueError("Handoff intent does not match the original ticket execution")
                for input_id in intent.input_ids:
                    is_start = input_id == intent.source.request_id
                    evidence = matching_acp_input(parent if is_start else stored_input(session_id, input_id),
                                                  intent.source, "start" if is_start else "steer")
                    if verified and evidence["state"] != "accepted":
                        raise ValueError("Activated handoff has an unaccepted dependency")
            formal_limit = payload.get("settled_ticket_limit_instruction_id")
            if raw_instruction := payload.get("ticket_instruction_intent"):
                instruction = TicketInstructionIntent.model_validate(raw_instruction)
                original = stored_input(session_id, instruction.batch_id)
                primary = instruction.input_id == request_id
                member = row if primary else stored_input(session_id, instruction.input_id)
                start = matching_acp_input(row, instruction.source, "start")
                evidence = start if primary else matching_acp_input(member, instruction.source, "steer")
                applied = instruction.state == "applied"
                terminal = None
                if row["terminal_type"] is not None:
                    terminal = verify_ticket_terminal(row["terminal_type"], row["terminal"], request_id,
                                                      row["terminal_attempt"], instruction.terminal_attempt_id)
                displayed = terminal.ticket_supplement if terminal is not None else None
                expected_receipt = instruction.supplement_receipt(payload) if terminal is not None else None
                expected_status = expected_receipt.status if expected_receipt is not None else None
                applied_limit = applied and instruction.kind == "limit"
                candidate = payload.get("ticket_batch_candidate_for")
                context = saved_context(session_id, row)
                if candidate is None and instruction.kind == "limit" and context is not None:
                    if context.origin == RequestRef(session_id, instruction.batch_id, user_id):
                        candidate = context.origin.request_id
                if (instruction.source.request_id != request_id or member["payload"]["operation"].get("content") != instruction.message
                        or candidate != instruction.batch_id
                        or TicketInstructionIntent.scope_digest(payload["knowledge"]) != instruction.scope_sha256
                        or original["payload"].get("ticket_batch") not in {"registered", "finishing", "stopped"}
                        or instruction.state == "pending_confirmation" and (terminal is not None or row["state"] != "running")
                        or (terminal is not None) != (instruction.terminal_attempt_id is not None)
                        or displayed != expected_status or row["receipt"] != expected_receipt
                        or formal_limit != (instruction.input_id if applied_limit else None)):
                    raise ValueError("Ticket instruction binding or projection changed")
                if applied:
                    if (terminal is None or terminal.status != "success" or start["state"] != "accepted" or evidence["state"] != "accepted"
                            or applied_limit and original["payload"].get("ticket_batch") not in {"finishing", "stopped"}
                            or (instruction.kind != "limit" or expected_status == "adopted") and adopted_ticket_batch(payload) != instruction.batch_id
                            or instruction.kind != "limit" and bool(payload.get("ticket_batch_progress_only")) != (instruction.kind == "progress")):
                        raise ValueError("Applied ticket instruction has no matching accepted input and outcome")
                    if applied_limit:
                        latest = stored_input(session_id, original["payload"].get("ticket_batch_limit_request_id"))
                        if (latest["rowid"] < member["rowid"]
                                or latest["owner"] == request_id and latest["request_id"] != instruction.input_id
                                or payload.get("finish_ticket_batch_for") == instruction.batch_id
                                and payload.get("finish_ticket_batch_instruction_id") != instruction.input_id):
                            raise ValueError("Applied limit selected a different human input")
            elif formal_limit is not None:
                raise ValueError("Settled limit has no instruction")
            if parent_id := payload.get("return_handoff_parent"):
                parent = stored_input(session_id, parent_id)
                if not confirmed_handoff_opening({**parent, "delivery_state": parent["delivery"]}):
                    raise ValueError("Ticket return has no successful native opening")
        # A copied result belongs to the fork's retained transcript. Its input
        # provenance stays in that prefix even after the source is deleted.
        # Locate a copied carrier by attempt context so losing the terminal
        # key does not remove the result from verification.
        for request_id, message_type, raw, raw_receipt, attempt_request_id, attempt_id, copied_input in db.execute("""
          WITH results AS (
            SELECT m.terminal_request_id,m.type,m.role,m.content,
              m.tool_input -> '$.ticket_supplement_receipt' AS receipt,
              json_extract(m.tool_input,'$.attempt_context.request_id') AS attempt_request,
              json_extract(m.tool_input,'$.attempt_context.attempt_id') AS attempt,
              CASE WHEN s.origin='fork' AND s.backend='antigravity-cli' AND m.seq<=s.fork_after_seq
                  AND i.request_id IS NULL THEN (
                SELECT json_extract(u.tool_input,'$.copied_input') FROM messages u
                 WHERE u.session_id=m.session_id AND u.seq<m.seq AND u.role='user' AND u.type='text'
                   AND json_extract(u.tool_input,'$.request_context.request_id')=json_extract(m.tool_input,'$.attempt_context.request_id')
                   AND json_extract(u.tool_input,'$.copied_input.request_id')=json_extract(m.tool_input,'$.attempt_context.request_id')
                   AND json_extract(u.tool_input,'$.copied_input.execution_owner')=json_extract(m.tool_input,'$.attempt_context.request_id')
                   AND json_extract(u.tool_input,'$.copied_input.source_session_id')<>m.session_id
                 LIMIT 1
              ) END AS copied_input
              FROM messages m JOIN sessions s ON s.id=m.session_id
              LEFT JOIN client_submissions i ON i.session_id=m.session_id AND i.request_id=m.terminal_request_id
             WHERE (CASE WHEN json_valid(m.content) THEN json_type(m.content,'$.ticket_supplement') END IS NOT NULL
                 OR CASE WHEN json_valid(m.tool_input) THEN json_type(m.tool_input,'$.ticket_supplement_receipt') END IS NOT NULL)
               AND json_extract(i.payload,'$.ticket_instruction_intent') IS NULL
          )
          SELECT terminal_request_id,type,content,receipt,attempt_request,attempt,copied_input FROM results
          WHERE terminal_request_id IS NOT NULL OR (role='system' AND copied_input IS NOT NULL)
        """):
            settlement = TicketSupplementReceipt.model_validate_json(raw_receipt)
            outcome = verify_ticket_terminal(message_type, json.loads(raw), request_id, (attempt_request_id, attempt_id),
                                             settlement.attempt_id)
            if not copied_input or outcome.ticket_supplement != settlement.status:
                raise ValueError("Ticket result has no matching instruction or copied input")
            copied = json.loads(copied_input)
            delivery = copied["delivery_state"]
            raw_inputs = copied["native_inputs"]
            if not isinstance(raw_inputs, list) or any(
                not isinstance(proof, dict) or proof.get("transport") != "antigravity-acp" or "kind" not in proof
                for proof in raw_inputs
            ):
                raise ValueError("Copied native proof must explicitly identify its ACP input kind")
            inputs = [AcpNativeInputEvidence.model_validate(proof) for proof in raw_inputs]
            if (delivery not in {"none", "unknown", "confirmed"} or any(proof.input_id != request_id for proof in inputs)
                    or settlement.state == "applied" and (outcome.status != "success" or delivery != "confirmed"
                        or not any(proof.kind == "start" and proof.state == "accepted"
                                   and proof.attempt_id == settlement.attempt_id for proof in inputs))):
                raise ValueError("Copied ticket settlement does not match the carrier's ACP proof")
    except (ValueError, TypeError, KeyError):
        raise RuntimeError("Primary database contains invalid ACP ticket collaboration evidence") from None


def _verify_compact_results(db: sqlite3.Connection) -> None:
    from .models import RuntimeMetadata, TurnOutcome
    from .session_operations import validate_compact_effect
    from .submission_models import (
        NATIVE_INPUT_BACKENDS,
        AcpNativeInputEvidence,
        decode_native_input,
    )

    try:
        rows = db.execute("""
            SELECT m.session_id, s.backend, m.terminal_request_id, m.role, m.type, m.content, i.request_id,
                   json_extract(i.payload, '$.operation.kind'),
                   s.origin='fork' AND m.seq<=s.fork_after_seq,
                   m.tool_input, m.runtime_metadata, i.native_inputs
              FROM messages m JOIN sessions s ON s.id=m.session_id
              LEFT JOIN client_submissions i
                ON i.session_id=m.session_id AND i.request_id=COALESCE(
                    m.terminal_request_id,
                    CASE WHEN m.role='system' AND m.type='result' AND json_valid(m.tool_input)
                         THEN json_extract(m.tool_input, '$.attempt_context.request_id') END)
             WHERE json_extract(i.payload, '$.operation.kind')='compact'
                OR CASE WHEN json_valid(m.runtime_metadata)
                    THEN json_type(m.runtime_metadata, '$.compact_copy_request_id') END IS NOT NULL
                OR CASE WHEN m.type='result' AND m.terminal_request_id IS NOT NULL AND json_valid(m.tool_input)
                    THEN json_type(m.tool_input, '$.imported_compact') END IS NOT NULL
                OR (s.origin='fork' AND m.seq<=s.fork_after_seq AND m.terminal_request_id IS NOT NULL
                    AND m.role='system' AND m.type='result' AND i.request_id IS NULL
                    AND CASE WHEN json_valid(m.tool_input)
                        THEN json_type(m.tool_input, '$.copied_compact') END IS NOT NULL)
                OR (m.terminal_request_id IS NOT NULL AND CASE WHEN json_valid(m.content) THEN
                        json_extract(m.content, '$.operation')='compact'
                        OR json_extract(m.content, '$.compact') IS NOT NULL END)
        """)
        for (session_id, backend, request_id, role, message_type, raw, input_id,
             operation, copied, raw_tool_input, raw_metadata, native_inputs) in rows:
            outcome = TurnOutcome.model_validate_json(raw)
            if (request_id is None or role != "system" or message_type != "result" or outcome.request_id != request_id
                    or outcome.operation != "compact"
                    or "kind" not in outcome.model_fields_set):
                raise ValueError("Compact outcome does not match its stored operation")
            # Match the historical reader's outer types before treating a
            # missing member as a legacy omission.
            tool_input = json.loads(raw_tool_input) if raw_tool_input is not None else None
            if tool_input is not None and not isinstance(tool_input, dict):
                raise ValueError("Compact terminal tool input must be an object")
            tool_input = tool_input or {}
            metadata = json.loads(raw_metadata) if raw_metadata is not None else None
            if metadata is not None and not isinstance(metadata, dict):
                raise ValueError("Compact terminal runtime metadata must be an object")
            has_copy_request = metadata is not None and "compact_copy_request_id" in metadata
            copy_request = metadata.pop("compact_copy_request_id", None) if metadata is not None else None
            if metadata is not None and (metadata or not has_copy_request):
                RuntimeMetadata.model_validate(metadata)
            imported = "imported_compact" in tool_input
            if imported:
                if (tool_input["imported_compact"] is not True or input_id is not None or has_copy_request
                        or "copied_compact" in tool_input or outcome.final_answer is not None):
                    raise ValueError("Imported Compact history cannot carry original execution evidence")
            elif (input_id is not None and operation != "compact") or (input_id is None and not copied):
                raise ValueError("Compact outcome does not match its stored operation")
            context = tool_input.get("attempt_context")
            if "attempt_context" in tool_input and (not isinstance(context, dict) or context.get("request_id") != request_id
                                                    or not isinstance(context.get("attempt_id"), str) or not context["attempt_id"]):
                raise ValueError("Compact terminal has invalid attempt context")
            inputs = json.loads(native_inputs) if native_inputs is not None else []
            copied_proof = has_copy_request or (copied and input_id is None and "copied_compact" in tool_input)
            if copied_proof:
                if not copied or input_id is not None or copy_request != request_id:
                    raise ValueError("Compact fork terminal has no matching copy evidence")
                proof = tool_input.get("copied_compact")
                if (not isinstance(proof, dict) or proof["request_id"] != request_id
                        or not isinstance(proof["source_session_id"], str) or not proof["source_session_id"]
                        or proof["source_session_id"] == session_id):
                    raise ValueError("Compact result has invalid fork provenance")
                inputs = proof["native_inputs"]
            if not isinstance(inputs, list):
                raise ValueError("Compact result has an invalid native input list")
            compact = outcome.compact
            original = None
            if inputs:
                evidence = [decode_native_input(item) for item in inputs]
                if (any(item.input_id != request_id or item.kind != "compact"
                        or NATIVE_INPUT_BACKENDS[item.transport] != backend for item in evidence)
                        or len({item.attempt_id for item in evidence}) != len(evidence)):
                    raise ValueError("Compact result does not match its native input")
                original = next((item for item in evidence if context and item.attempt_id == context["attempt_id"]), None)
                if original is None:
                    raise ValueError("Compact terminal does not name its original native attempt")
                if compact is not None:
                    for field in ("connection_generation", "thread_id", "turn_id"):
                        reported = getattr(compact, field)
                        # An interrupted or failed result can predate stronger native proof.
                        if (reported is not None or compact.effect == "applied") and reported != getattr(original, field, None):
                            raise ValueError("Compact result disagrees with its native connection or target")
            if (compact is not None and compact.request_returned and (input_id is not None or copied_proof)
                    and (not isinstance(original, AcpNativeInputEvidence)
                         or original.state != "accepted" or original.stop_reason != "end_turn")):
                raise ValueError("A returned compact request needs its accepted ACP response")
            if (backend == "codex" and (input_id is not None or copied_proof)
                    and compact is not None and (compact.effect == "applied" or outcome.status == "success")
                    and (compact.effect != "applied" or original is None or original.state != "accepted" or not compact.turn_id
                         or not compact.item_ids or any(not item.strip() for item in compact.item_ids))):
                raise ValueError("Codex compaction requires an accepted root and a completed item")
            validate_compact_effect(compact, outcome.status)
    except (ValueError, TypeError, KeyError):
        raise RuntimeError("Primary database contains an invalid current compact result") from None


def verify_wiki(db: sqlite3.Connection, registration: dict) -> int:
    """Check durable authority; missing derived indexes remain rebuildable."""
    from .wiki import (
        grants,
        job_controls,
        job_events,
        job_items,
        maintenance_inputs,
        maintenance_selections,
        protocols,
        recovery_state,
        source_bindings,
    )
    from .wiki.schema import VERSION, validate_filesystem_ledger
    from .wiki.storage_verification import _catalog, _reference

    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version != VERSION:
        raise RuntimeError("Wiki ledger does not match the current storage format")
    expected, markers, repairable, replaceable = _reference()
    actual = _catalog(db)
    for key, value in expected.items():
        if key not in actual:
            if key in repairable:
                continue
        elif actual[key] == value:
            continue
        elif key in replaceable and actual[key][0] == value[0]:
            allowed = replaceable[key]
            if allowed is None or actual[key] in allowed:
                continue
        raise RuntimeError("Wiki ledger does not have the current durable structure")
    # Registration reads receipts and their source observations. Check their tables first.
    markers["registration_config"] = protocols.require_registration(db)
    if protocols.require_store_reader(db):
        markers.update(registration=2, external_withdrawal=1)
    if dict(db.execute("SELECT name,version FROM wiki_protocols")) != markers or actual.keys() - expected.keys():
        raise RuntimeError("Wiki ledger contains an incompatible structure or protocol")
    validate_filesystem_ledger(db)
    source_bindings.validate(db)
    grants.require(db)
    maintenance_selections.require(db)
    job_controls.require(db)
    job_events.require(db)
    recovery_state.require(db)
    maintenance_inputs.require(db)
    binding = db.execute("SELECT root,vault_id FROM filesystem_state WHERE singleton=1").fetchone()
    if binding is None or dict(binding) != {key: registration[key] for key in ("root", "vault_id")}:
        raise RuntimeError("Wiki registration has a different durable ledger binding")
    expected_root = Path(registration["root"])
    for path, path_key in db.execute("SELECT path,path_key FROM wiki_path_reservations"):
        try:
            expected_key = grants.reservation_path_key(expected_root, path)
        except ValueError as error:
            raise RuntimeError("Wiki path reservation has an invalid path") from error
        if path_key != expected_key:
            raise RuntimeError("Wiki path reservation has a different durable ledger binding")
    for row in db.execute("SELECT items,payload FROM jobs"):
        job_items.decode(row[0])
        job_items.decode_payload(row[1])
    return version


def verify_storage(config: Settings) -> dict:
    """Inspect all configured ledgers, including real committed WAL contents."""
    main_path = persistent_database_file(config.db_path)
    if main_path is None:
        raise RuntimeError("Publication requires the retained primary database")
    with _reader(main_path) as db:
        main_version = verify_main(db)
    return {"passed": True, "read_only": True, "main_integrity": "ok",
            "main_format_version": main_version, "registered_wiki_ledgers": _verify_registered_wikis(config)}


def _verify_registered_wikis(config: Settings) -> list[dict]:
    """One complete registration/ledger check across publication phases."""
    from .service_installation import _wiki_registration_candidates
    from .wiki.protocols import read_registration
    from .wiki.store import WikiError

    ledgers = []
    for state in _wiki_registration_candidates(config):
        file = state / "config.json"
        try:
            file.lstat()
        except FileNotFoundError:
            continue
        try:
            registration = read_registration(state)
        except WikiError as error:
            raise RuntimeError(f"Wiki registration could not be verified at {file}: {error}") from error
        with _reader(state / "index.sqlite3") as db:
            version = verify_wiki(db, registration)
        ledgers.append({"schema_version": version, "protocols_complete": True})
    return ledgers
