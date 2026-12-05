"""Validate versioned history against facts from the same SQLite snapshot."""

from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass, field, replace
from functools import lru_cache
from math import isfinite
from typing import TYPE_CHECKING, Any, Literal, get_args

from pydantic import TypeAdapter, ValidationError

from .harness.antigravity_output import (
    ACP_CHILD_STOP_STATUS,
    ACP_COMMAND_CARD_NAME,
    ACP_SUBAGENT_TOOL_NAMES,
    ACP_UNNAMED_TOOL,
    AcpCommandCall,
    AcpCommandDelta,
    AcpCommandOrder,
    acp_command_delta,
    is_acp_subagent_invocation,
    query_has_competing_launch,
)
from .message_relations import (
    ACP_ORIGIN_FIELDS,
    CODEX_GENERATION_FIELDS,
    RELATION_FALLBACK_BYTES,
    UNINDEXABLE_MESSAGES,
    scoped_relation_join,
    unindexed_candidate_ctes,
)
from .models import (
    FinalAnswerRef,
    MessageContent,
    MessageRead,
    RuntimeCompactionMessage,
    RuntimeMessageKind,
    RuntimeMetadata,
    RuntimeTerminalMetadata,
    RuntimeToolEnvelope,
    RuntimeToolResultMessage,
    RuntimeToolUseMessage,
    ToolPatchEnvelope,
    ToolPatchMessage,
    TurnOutcome,
    VersionedTurnOutcome,
)
from .runtime_records import (
    AcpRecordSource,
    AcpResumeExit,
    ClaudeRecordSource,
    CodexPendingWorkInput,
    CodexRecordSource,
    NativeResponseEvidence,
    NativeWorkObservation,
    NativeWorkRef,
    RecordSource,
    RuntimeAttemptContext,
    RuntimeRecord,
    RuntimeTerminalInput,
    ToolPatchUpdate,
    ToolSourceKey,
    VersionedFinalAnswerRef,
    child_key,
    has_versioned_record,
    matches_answer_source,
    root_key,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from .submission_models import AcpNativeInputEvidence, ResumeAuditScope


_PENDING_WORK_INPUT = TypeAdapter(CodexPendingWorkInput)
_TERMINAL_INPUT = TypeAdapter(RuntimeTerminalInput)


class RuntimeRecordError(ValueError):
    def __init__(self, code: str = "invalid_runtime_record") -> None:
        super().__init__(code)


class MessageRelationsUnconfirmed(RuntimeRecordError):
    def __init__(self) -> None:
        super().__init__("message_runtime_relations_unconfirmed")


class RuntimeRecordReadBudgetExceeded(RuntimeRecordError):
    def __init__(self) -> None:
        super().__init__("runtime_record_read_budget_exceeded")


FACT_COLUMNS = "m.seq,m.role,m.type,m.content,m.runtime_metadata,m.tool_input,m.terminal_request_id"
_RELATION_KEYS = "SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]')"
# The iterative fallback checks every token. Account for its total input
# independently of the normal decoder before starting any fallback scans.
_DEEP_RELATION = "deep"
_INVALID_RELATION = "invalid"


def _relation_scopes(*, indexed: bool = False, command_candidates: bool = False, resume_audit: bool = False) -> str:
    bounds = """
          AND m.seq<(SELECT max(association_seq) FROM windows)
          AND m.type IN ('tool_use','tool_patch','tool_result','tool_progress')
    """ if command_candidates else ""
    if resume_audit:
        # Filter valid metadata before decoding payloads. Match every scope
        # claim so duplicate identities still reach the strict verifier.
        bounds = """
            AND m.seq<(SELECT max(terminal_seq) FROM attempts)
            AND m.type IN ('native_subagent','tool_use','tool_patch','tool_result','tool_progress')
            AND CASE WHEN json_valid(m.runtime_metadata) THEN EXISTS (
                SELECT 1 FROM json_each(m.runtime_metadata) r CROSS JOIN attempts a
                WHERE r.key='request_id' AND r.atom=a.request AND m.seq<a.terminal_seq
                AND EXISTS (SELECT 1 FROM json_each(m.runtime_metadata) j WHERE j.key='attempt_id' AND j.atom=a.attempt)
            ) ELSE 1 END
        """
    project_acp = int(command_candidates or resume_audit)
    scopes = ":scopes" if indexed else "?"
    origin = ("candidate_ids i CROSS JOIN messages m ON m.id=i.id" if indexed else "messages m")
    condition = ("m.session_id=:session AND (:through_id IS NULL OR m.id<=:through_id)" if indexed
                 else "m.session_id=? AND (? IS NULL OR m.id<=?) AND m.runtime_metadata IS NOT NULL")
    decode = f"octopus_runtime_relation_keys(CAST(m.runtime_metadata AS BLOB),CAST(m.type AS BLOB),{scopes},0,{project_acp})"
    oversized_guard = ""
    fallback_claims = f"d.claims='{_DEEP_RELATION}'"
    if resume_audit:
        decode = f"CASE WHEN length(CAST(m.runtime_metadata AS BLOB))<=131072 THEN {decode} ELSE 'oversized' END"
        oversized_guard = "AND count(*) FILTER (WHERE d.claims='oversized')=0"
        fallback_claims = f"d.claims IN ('{_DEEP_RELATION}','oversized')"
    return f"""
    decoded AS MATERIALIZED (
        SELECT m.id,m.type AS kind,
            {decode} AS claims
        FROM {origin}
        WHERE {condition} {bounds}
    ),
    fallback_budget AS MATERIALIZED (
        SELECT coalesce(sum(length(CAST(m.runtime_metadata AS BLOB))),0)<={RELATION_FALLBACK_BYTES}
               {oversized_guard} AS available
        FROM decoded d CROSS JOIN messages m ON m.id=d.id WHERE {fallback_claims}
    ),
    headers AS MATERIALIZED (
        SELECT d.id,d.kind,CASE WHEN d.claims='{_DEEP_RELATION}' THEN (
            SELECT octopus_runtime_relation_keys(CAST(m.runtime_metadata AS BLOB),CAST(d.kind AS BLOB),{scopes},1,{project_acp})
            FROM messages m WHERE m.id=d.id
        ) ELSE d.claims END AS claims
        FROM fallback_budget b CROSS JOIN decoded d
        WHERE b.available
    ),
    scoped AS MATERIALIZED (
        SELECT h.*,json_extract(s.value,'$[0]') AS request,json_extract(s.value,'$[1]') AS attempt
        FROM headers h JOIN json_each(CASE WHEN h.claims!='{_INVALID_RELATION}' THEN h.claims END,'$.scopes') s
    )
"""


_RELATION_SCOPES = _relation_scopes(indexed=True)


def _unindexed_scopes(*, commands: bool = False) -> str:
    """Use the bounded original-row parser before expanding any discovered links."""
    rows = UNINDEXABLE_MESSAGES
    if commands:
        rows += " AND seq<(SELECT max(association_seq) FROM windows)"
    return f"""
        WITH {unindexed_candidate_ctes(rows)}, candidate_ids(id) AS (SELECT id FROM unindexed_candidates),
        {_relation_scopes(indexed=True, command_candidates=commands)}
        SELECT id,kind,claims,request,attempt FROM scoped
        UNION ALL
        SELECT NULL,NULL,NULL,NULL,NULL FROM fallback_budget,unindexed_budget
        WHERE NOT fallback_budget.available OR NOT unindexed_budget.available
        UNION ALL
        SELECT NULL,'invalid',NULL,NULL,NULL
        WHERE EXISTS (SELECT 1 FROM headers WHERE claims='{_INVALID_RELATION}')
    """


UNINDEXED_SCOPED_RELATIONS = _unindexed_scopes()

# A recognized update does not create an opening. Validate updates from
# matched calls in SQLite so their off-page bodies need not be returned.
_PATCH_IS_UPDATE = """
    EXISTS (SELECT 1 FROM message_runtime_relations r
            WHERE r.message_id=m.id AND r.relation='patch_mode' AND r.value='update')
"""
_ACP_COMMAND_EVIDENCE = """
    octopus_acp_command_delta(m.seq,m.role,m.type,CAST(m.tool_name AS BLOB),CAST(m.content AS BLOB),
                             CAST(m.tool_input AS BLOB),m.is_error,CAST(m.runtime_metadata AS BLOB))
"""
_ACP_RESUME_AUDIT = f"""
    WITH attempts(slot,request,attempt,terminal_seq,root,rpc,connection) AS (
        SELECT CAST(key AS INTEGER),json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]'),
               json_extract(value,'$[3]'),json_extract(value,'$[4]'),json_extract(value,'$[5]')
        FROM json_each(?)
    ), {_relation_scopes(resume_audit=True)},
    selected AS MATERIALIZED (
        SELECT a.slot,m.id,
            length(CAST(m.runtime_metadata AS BLOB))+coalesce(length(CAST(m.tool_input AS BLOB)),0)
            + coalesce(length(CAST(m.tool_name AS BLOB)),0)
            + CASE WHEN m.type='tool_patch' THEN coalesce(length(CAST(m.content AS BLOB)),0) ELSE 0 END AS bytes
        FROM scoped s JOIN attempts a USING (request,attempt) JOIN messages m ON m.id=s.id
        WHERE m.seq<a.terminal_seq AND (m.type='native_subagent' OR EXISTS (
            SELECT 1 FROM json_each(s.claims,'$.acp_origins') AS origin
            WHERE EXISTS (SELECT 1 FROM json_each(origin.value,'$[0]') WHERE value=a.root)
              AND EXISTS (SELECT 1 FROM json_each(origin.value,'$[2]') WHERE value=a.rpc)
              AND EXISTS (SELECT 1 FROM json_each(origin.value,'$[3]') WHERE value=a.connection)
        )) LIMIT 4097
    ), budget AS (SELECT count(*)<=4096 AND coalesce(sum(bytes),0)<=8388608
                        AND coalesce(max(bytes),0)<=262144
                        AND NOT EXISTS (SELECT 1 FROM selected GROUP BY slot HAVING count(*)>512)
                        AS available FROM selected)
    SELECT s.slot,m.seq,m.role,m.type,m.runtime_metadata,m.type='native_subagent',
           CASE WHEN m.type='native_subagent' THEN m.tool_input END,NULL,
           CASE WHEN m.type IN ('tool_use','tool_patch','tool_result') THEN
               octopus_acp_command_delta(m.seq,m.role,m.type,CAST(m.tool_name AS BLOB),
                    CASE WHEN m.type='tool_patch' THEN CAST(m.content AS BLOB) END,
                    CAST(m.tool_input AS BLOB),m.is_error,CAST(m.runtime_metadata AS BLOB)) END
    FROM budget b CROSS JOIN selected s JOIN messages m ON m.id=s.id WHERE b.available
    UNION ALL
    SELECT NULL,NULL,NULL,NULL,NULL,0,NULL,NULL,NULL
    FROM budget b, fallback_budget f WHERE NOT b.available OR NOT f.available
        OR EXISTS (SELECT 1 FROM headers WHERE claims='{_INVALID_RELATION}')
    ORDER BY 2
"""
# Indexed keys give a superset. The original claims decide exact membership,
# including which source object supplied a combination of identity fields.
# A row can have both usable keys and an unindexable declaration. Resolve the
# fallback outcome before opening original rows via either candidate path.
_RELATED_FACTS = f"""
    WITH RECURSIVE
    page_cards(request,attempt,card) AS ({_RELATION_KEYS} FROM json_each(:cards)),
    page_calls(request,attempt,call) AS ({_RELATION_KEYS} FROM json_each(:calls)),
    unindexed AS MATERIALIZED ({UNINDEXED_SCOPED_RELATIONS}),
    unindexed_cards AS MATERIALIZED (
        SELECT u.*,c.value AS card FROM unindexed u JOIN json_each(u.claims,'$.cards') c
    ),
    candidate_cards(request,attempt,card) AS (
        SELECT request,attempt,card FROM page_cards
        UNION
        SELECT p.request,p.attempt,parent.value
        FROM candidate_cards p {scoped_relation_join('card', 'p.card')}
        CROSS JOIN message_runtime_relations parent ON parent.message_id=r.message_id AND parent.relation='parent'
        UNION
        SELECT p.request,p.attempt,parent.value FROM candidate_cards p
        JOIN unindexed_cards u USING (request,attempt,card) JOIN json_each(u.claims,'$.parents') parent
    ),
    card_ids AS MATERIALIZED (
        SELECT DISTINCT p.request,p.attempt,r.message_id
        FROM candidate_cards p {scoped_relation_join('card', 'p.card')}
    ),
    unindexed_work AS MATERIALIZED (
        SELECT DISTINCT u.id,u.request,u.attempt,u.claims
        FROM candidate_cards p JOIN unindexed_cards u USING (request,attempt,card)
    ),
    candidate_calls(request,attempt,call) AS (
        SELECT request,attempt,call FROM page_calls
        UNION
        SELECT p.request,p.attempt,trigger.value FROM card_ids p
        CROSS JOIN message_runtime_relations trigger ON trigger.message_id=p.message_id AND trigger.relation='trigger'
        UNION
        SELECT u.request,u.attempt,trigger.value FROM unindexed_work u JOIN json_each(u.claims,'$.triggers') trigger
    ),
    candidate_generations(request,attempt,generation) AS (
        SELECT DISTINCT p.request,p.attempt,source.value FROM card_ids p
        CROSS JOIN message_runtime_relations source ON source.message_id=p.message_id AND source.relation='codex_generation'
        UNION
        SELECT u.request,u.attempt,json_array(json_extract(g.value,'$[0]'),json_extract(g.value,'$[1]'),
            json_extract(g.value,'$[2]'),json_extract(g.value,'$[3]'))
        FROM unindexed_work u JOIN json_each(u.claims,'$.generations') g
    ),
    indexed_ids(id) AS (
        SELECT message_id FROM card_ids
        UNION SELECT r.message_id FROM candidate_calls p {scoped_relation_join('call', 'p.call')}
        UNION SELECT r.message_id FROM candidate_generations p {scoped_relation_join('codex_generation', 'p.generation')}
        UNION SELECT r.message_id FROM candidate_generations p
            {scoped_relation_join('codex_ambiguous_turn', "json_extract(p.generation,'$[3]')")}
    ),
    candidate_ids(id) AS MATERIALIZED (
        SELECT id FROM indexed_ids
        WHERE NOT EXISTS (SELECT 1 FROM unindexed WHERE id IS NULL)
            AND id NOT IN (SELECT id FROM unindexed)
    ),
    {_RELATION_SCOPES},
    linked(id,kind,claims,request,attempt) AS MATERIALIZED (
        SELECT id,kind,claims,request,attempt FROM scoped
        UNION ALL SELECT id,kind,claims,request,attempt FROM unindexed WHERE id IS NOT NULL
    ),
    card_members AS MATERIALIZED (
        SELECT s.*,c.value AS card FROM linked s JOIN json_each(s.claims,'$.cards') c
    ),
    cards(request,attempt,card) AS (
        SELECT request,attempt,card FROM page_cards
        UNION
        SELECT m.request,m.attempt,p.value FROM card_members m
        JOIN cards c USING (request,attempt,card) JOIN json_each(m.claims,'$.parents') p
    ),
    work AS MATERIALIZED (
        SELECT DISTINCT m.id,m.claims,m.request,m.attempt
        FROM card_members m JOIN cards c USING (request,attempt,card)
    ),
    call_members AS MATERIALIZED (
        SELECT m.id,m.request,m.attempt,t.value AS call
        FROM linked m JOIN json_each(m.claims,'$.calls') t
        WHERE m.kind IN ('tool_use','tool_result','tool_progress','tool_patch')
    ),
    command_calls(request,attempt,call) AS MATERIALIZED (
        SELECT DISTINCT w.request,w.attempt,t.value FROM work w
        JOIN json_each(w.claims,'$.triggers') t
        WHERE json_extract(w.claims,'$.command')=1
    ),
    calls(request,attempt,call) AS (
        SELECT request,attempt,call FROM page_calls
        UNION
        SELECT w.request,w.attempt,t.value FROM work w JOIN json_each(w.claims,'$.triggers') t
    ),
    command_members AS MATERIALIZED (
        SELECT DISTINCT m.id FROM call_members m JOIN command_calls c USING (request,attempt,call)
    ),
    generations AS MATERIALIZED (
        SELECT DISTINCT w.request,w.attempt,s.value AS generation
        FROM work w JOIN json_each(w.claims,'$.generations') s
    ),
    generation_members AS MATERIALIZED (
        SELECT c.id,c.request,c.attempt,s.value AS generation
        FROM linked c JOIN json_each(c.claims,'$.generations') s
    ),
    generation_groups AS MATERIALIZED (
        SELECT request,attempt,json_group_array(json(generation)) AS keys
        FROM generations GROUP BY request,attempt
    ),
    ambiguous_generations AS MATERIALIZED (
        SELECT c.id,c.request,c.attempt,s.value AS claims
        FROM linked c JOIN json_each(c.claims,'$.ambiguous_generations') s
    ),
    matches(id,call_match) AS (
        SELECT id,0 FROM work
        UNION ALL
        SELECT m.id,0 FROM generation_members m JOIN generations g USING (request,attempt,generation)
        UNION ALL
        SELECT m.id,0 FROM generation_groups g
        CROSS JOIN ambiguous_generations m USING (request,attempt)
        WHERE octopus_runtime_scope_overlap(g.keys,m.claims)
        UNION ALL
        SELECT m.id,1 FROM call_members m JOIN calls c USING (request,attempt,call)
    ),
    related AS MATERIALIZED (
        SELECT id,max(call_match) AS call_match FROM matches GROUP BY id
    ),
    anchors AS MATERIALIZED (
        SELECT m.id,r.call_match,CASE WHEN m.type='native_subagent' THEN 1
             WHEN NOT r.call_match THEN 0
             WHEN m.type!='tool_patch' THEN 1
             ELSE NOT ({_PATCH_IS_UPDATE}) END AS read_payload
        FROM related r CROSS JOIN messages m ON m.id=r.id
        WHERE m.seq NOT IN (SELECT value FROM json_each(:page_seqs))
    )
    SELECT m.seq,m.role,m.type,CAST(m.runtime_metadata AS BLOB),a.read_payload,
        CASE WHEN a.read_payload THEN CAST(m.tool_input AS BLOB) END,
        CASE WHEN a.read_payload AND m.type='tool_patch' THEN CAST(m.content AS BLOB) END,
        CASE WHEN c.id IS NOT NULL AND m.type IN ('tool_use','tool_result','tool_patch')
             THEN {_ACP_COMMAND_EVIDENCE}
             WHEN a.call_match AND NOT a.read_payload AND m.type='tool_patch'
                  AND NOT octopus_runtime_tool_update_valid(CAST(m.content AS BLOB),CAST(m.tool_input AS BLOB))
             THEN 'null' END
    FROM anchors a CROSS JOIN messages m ON m.id=a.id
    LEFT JOIN command_members c ON c.id=m.id
    UNION ALL
    SELECT NULL,NULL,NULL,NULL,0,NULL,NULL,NULL FROM fallback_budget WHERE NOT available
    UNION ALL
    SELECT NULL,'invalid',NULL,NULL,0,NULL,NULL,NULL
    WHERE EXISTS (SELECT 1 FROM headers WHERE claims='{_INVALID_RELATION}')
    UNION ALL
    SELECT NULL,kind,NULL,NULL,0,NULL,NULL,NULL FROM unindexed WHERE id IS NULL
"""

# The query links are derived from verified card and tool facts. Select
# possible intervening launches by their metadata and original openings
# before reading their command evidence. A window containing a possible
# opening cannot be ruled out by another claim. A continuation stays in
# scope until its first claimed row proves an opening outside the window.
_COMMAND_LAUNCH_FACTS = f"""
    WITH windows AS MATERIALIZED (
        SELECT json_extract(value,'$[0]') AS request, json_extract(value,'$[1]') AS attempt,
            json_array({','.join(f"json_extract(value,'$[2][{i}]')" for i in range(len(ACP_ORIGIN_FIELDS) + 2))}) AS origin,
            json_extract(value,'$[3]') AS lower_seq,
            json_extract(value,'$[4]') AS query_opening, json_extract(value,'$[5]') AS association_seq
        FROM json_each(:windows)
    ),
    unindexed AS MATERIALIZED ({_unindexed_scopes(commands=True)}),
    unindexed_calls AS MATERIALIZED (
        SELECT u.id,m.seq,u.request,u.attempt,c.value AS call,u.claims
        FROM unindexed u CROSS JOIN messages m ON m.id=u.id JOIN json_each(u.claims,'$.calls') c
    ),
    ambiguous_window_ids(request,attempt,association_seq,id) AS MATERIALIZED (
        SELECT p.request,p.attempt,p.association_seq,r.message_id FROM windows p
        {scoped_relation_join('acp_origin', 'p.origin', ambiguous_only=True, bounds='p.lower_seq<r.seq AND r.seq<p.association_seq')}
        UNION
        SELECT p.request,p.attempt,p.association_seq,r.message_id FROM windows p
        {scoped_relation_join('acp_ambiguous_origin', "json_extract(p.origin,'$[2]')",
                              ambiguous_only=True, bounds='p.lower_seq<r.seq AND r.seq<p.association_seq')}
        UNION
        SELECT p.request,p.attempt,p.association_seq,r.message_id FROM windows p
        {scoped_relation_join('ambiguous_command_call', "''", ambiguous_only=True, bounds='r.seq<p.association_seq')}
    ),
    window_keys(request,attempt,association_seq,call) AS MATERIALIZED (
        SELECT p.request,p.attempt,p.association_seq,r.call FROM windows p
        CROSS JOIN (SELECT 'acp_origin' AS kind UNION ALL SELECT 'acp_ambiguous_origin') claim
        CROSS JOIN message_relation_command_events r ON r.session_id=:session AND r.kind=claim.kind
            AND r.origin=CASE claim.kind WHEN 'acp_origin' THEN p.origin ELSE json_extract(p.origin,'$[2]') END
            AND r.request=p.request AND r.attempt=p.attempt
            AND p.lower_seq<r.available_seq AND r.available_seq<p.association_seq AND p.lower_seq<r.seq
            AND (:through_id IS NULL OR r.message_id<=:through_id)
        UNION
        SELECT i.request,i.attempt,i.association_seq,c.value FROM ambiguous_window_ids i
        CROSS JOIN message_runtime_relations c ON c.message_id=i.id AND c.relation='call'
        UNION
        SELECT p.request,p.attempt,p.association_seq,u.call FROM windows p
        JOIN unindexed_calls u USING (request,attempt) JOIN json_each(u.claims,'$.acp_origins') origin
        WHERE p.lower_seq<u.seq AND u.seq<p.association_seq
            AND octopus_runtime_scope_overlap(json_array(json(p.origin)),origin.value)
        UNION
        SELECT p.request,p.attempt,p.association_seq,u.call FROM windows p JOIN unindexed_calls u USING (request,attempt)
        CROSS JOIN message_runtime_relations n ON n.message_id=u.id AND n.relation='command_name'
        WHERE u.seq<p.association_seq
    ),
    active_calls AS MATERIALIZED (
        SELECT p.* FROM window_keys p
        WHERE EXISTS (SELECT 1 FROM (SELECT 1) {scoped_relation_join('call', 'p.call', bounds='r.seq<p.association_seq')}
            CROSS JOIN message_runtime_relations n ON n.message_id=r.message_id AND n.relation='command_name')
        OR EXISTS (SELECT 1 FROM unindexed_calls u
            CROSS JOIN message_runtime_relations n ON n.message_id=u.id AND n.relation='command_name'
            WHERE u.request=p.request AND u.attempt=p.attempt AND u.call=p.call AND u.seq<p.association_seq)
    ),
    candidate_ids(id) AS MATERIALIZED (
        SELECT DISTINCT r.message_id FROM active_calls p {scoped_relation_join('call', 'p.call', bounds='r.seq<p.association_seq')}
        WHERE NOT EXISTS (SELECT 1 FROM unindexed WHERE id IS NULL)
            AND r.message_id NOT IN (SELECT id FROM unindexed)
    ),
    {_relation_scopes(indexed=True, command_candidates=True)},
    linked(id,kind,claims,request,attempt) AS MATERIALIZED (
        SELECT id,kind,claims,request,attempt FROM scoped
        UNION ALL SELECT DISTINCT u.id,u.kind,u.claims,u.request,u.attempt FROM unindexed u
        JOIN unindexed_calls c ON (c.id,c.request,c.attempt)=(u.id,u.request,u.attempt)
        JOIN active_calls a ON (a.request,a.attempt,a.call)=(c.request,c.attempt,c.call) AND c.seq<a.association_seq
    ),
    origins AS MATERIALIZED (
        SELECT DISTINCT request,attempt,origin FROM windows
    ),
    audit AS MATERIALIZED (
        SELECT DISTINCT m.id,m.seq,s.request,s.attempt,o.origin,c.value AS call
        FROM linked s JOIN origins o USING (request,attempt) CROSS JOIN messages m ON m.id=s.id
        JOIN json_each(s.claims,'$.acp_origins') k JOIN json_each(s.claims,'$.calls') c
        WHERE octopus_runtime_scope_overlap(json_array(json(o.origin)),k.value)
    ),
    window_calls AS MATERIALIZED (
        SELECT w.request,w.attempt,w.origin,w.lower_seq,w.query_opening,w.association_seq,a.call,
            max(a.seq<w.query_opening
                AND (m.type='tool_use' OR (m.type='tool_patch' AND NOT ({_PATCH_IS_UPDATE})))) AS could_open
        FROM windows w JOIN audit a USING (request,attempt,origin) CROSS JOIN messages m ON m.id=a.id
        WHERE w.lower_seq<a.seq AND a.seq<w.association_seq
        GROUP BY w.request,w.attempt,w.origin,w.lower_seq,w.query_opening,w.association_seq,a.call
    ),
    named AS MATERIALIZED (
        SELECT w.* FROM window_calls w
        WHERE EXISTS (
            SELECT 1 FROM audit a CROSS JOIN messages m ON m.id=a.id
            WHERE a.request=w.request AND a.attempt=w.attempt AND a.origin=w.origin AND a.call=w.call
              AND a.seq<w.association_seq
              AND EXISTS (SELECT 1 FROM message_runtime_relations r
                          WHERE r.message_id=m.id AND r.relation='command_name')
        )
    ),
    first_claims AS MATERIALIZED (
        SELECT a.request,a.attempt,a.origin,a.call,min(a.seq) AS seq
        FROM audit a JOIN (
            SELECT DISTINCT request,attempt,origin,call FROM named WHERE NOT could_open
        ) w USING (request,attempt,origin,call)
        GROUP BY a.request,a.attempt,a.origin,a.call
    ),
    outside_claims AS MATERIALIZED (
        SELECT DISTINCT a.id,a.seq FROM named w JOIN first_claims f USING (request,attempt,origin,call)
        JOIN audit a USING (request,attempt,origin,call,seq)
        WHERE NOT w.could_open AND (a.seq<=w.lower_seq OR a.seq>w.query_opening)
    ),
    proved_openings AS MATERIALIZED (
        SELECT a.seq FROM outside_claims a CROSS JOIN messages m ON m.id=a.id
        WHERE CASE
            WHEN m.type='tool_use' THEN json_type({_ACP_COMMAND_EVIDENCE})='array'
            WHEN m.type='tool_patch' AND NOT ({_PATCH_IS_UPDATE}) THEN
                json_extract({_ACP_COMMAND_EVIDENCE},'$[0]')='snapshot'
            ELSE 0 END
    ),
    launches AS MATERIALIZED (
        SELECT w.* FROM named w LEFT JOIN first_claims f USING (request,attempt,origin,call)
        LEFT JOIN proved_openings p ON p.seq=f.seq
        WHERE w.could_open OR p.seq IS NULL OR (w.lower_seq<p.seq AND p.seq<=w.query_opening)
    ),
    selected AS MATERIALIZED (
        SELECT DISTINCT a.id FROM audit a JOIN launches w USING (request,attempt,origin,call)
        WHERE a.seq<w.association_seq
    )
    SELECT m.seq,m.role,m.type,CAST(m.runtime_metadata AS BLOB),0,NULL,NULL,{_ACP_COMMAND_EVIDENCE}
    FROM selected p CROSS JOIN messages m ON m.id=p.id
    UNION ALL
    SELECT NULL,NULL,NULL,NULL,0,NULL,NULL,NULL FROM fallback_budget WHERE NOT available
    UNION ALL
    SELECT NULL,'invalid',NULL,NULL,0,NULL,NULL,NULL
    WHERE EXISTS (SELECT 1 FROM headers WHERE claims='{_INVALID_RELATION}')
    UNION ALL
    SELECT NULL,kind,NULL,NULL,0,NULL,NULL,NULL FROM unindexed WHERE id IS NULL
"""
# Match exact bytes and return only known ASCII values to SQLite callers.
_ACP_SUBAGENT_NAME_CASES = " ".join(
    f"WHEN X'{value}' THEN CAST(X'{value}' AS TEXT)"
    for value in (name.encode("ascii").hex() for name in ACP_SUBAGENT_TOOL_NAMES)
)
_ACP_INVOCATION_TOOLS = f"""
    WITH page_calls(slot,request,attempt,call) AS (
        SELECT CAST(key AS INTEGER),json_extract(value,'$[0]'),json_extract(value,'$[1]'),json_extract(value,'$[2]')
        FROM json_each(:calls)
    ), {unindexed_candidate_ctes(UNINDEXABLE_MESSAGES + ' AND seq<:before_seq')},
    candidate_ids(id) AS MATERIALIZED (
        SELECT r.message_id FROM unindexed_budget b CROSS JOIN page_calls p {scoped_relation_join('call', 'p.call')}
        WHERE b.available AND r.seq<:before_seq
        UNION SELECT id FROM unindexed_candidates
    ), {_RELATION_SCOPES}
    SELECT p.slot,m.seq,CASE m.role WHEN 'assistant' THEN 'assistant' WHEN 'tool' THEN 'tool' END,
        m.type,CAST(m.runtime_metadata AS BLOB),
        CASE WHEN m.type='tool_use' THEN CASE CAST(m.tool_name AS BLOB)
            {_ACP_SUBAGENT_NAME_CASES}
        END END,
        CASE WHEN m.type='tool_patch' AND instr(CAST(m.content AS BLOB),X'00')=0 AND json_valid(m.content)
        THEN CASE WHEN json_type(m.content)='object' THEN (
            SELECT json_group_array(json_array(field_key,field_type,field_text))
            FROM (
                SELECT CASE CAST(j.key AS BLOB)
                    WHEN CAST('mode' AS BLOB) THEN 'mode'
                    WHEN CAST('name' AS BLOB) THEN 'name'
                    WHEN CAST('raw_input' AS BLOB) THEN 'raw_input'
                    WHEN CAST('raw_output' AS BLOB) THEN 'raw_output'
                    WHEN CAST('content' AS BLOB) THEN 'content'
                    ELSE 'unknown'
                END AS field_key, j.type AS field_type,
                CASE WHEN j.type='text' AND CAST(j.key AS BLOB) IN (CAST('mode' AS BLOB),CAST('name' AS BLOB))
                    THEN CASE CAST(j.value AS BLOB)
                        WHEN CAST('update' AS BLOB) THEN 'update'
                        WHEN CAST('snapshot' AS BLOB) THEN 'snapshot'
                        {_ACP_SUBAGENT_NAME_CASES}
                        WHEN X'' THEN NULL
                        ELSE 'other'
                    END
                END AS field_text
                FROM json_each(m.content) j LIMIT 6
            )
        ) END END
    FROM scoped s JOIN json_each(s.claims,'$.calls') c
    JOIN page_calls p ON p.request=s.request AND p.attempt=s.attempt AND p.call=c.value
    CROSS JOIN messages m ON m.id=s.id
    WHERE m.seq<:before_seq AND m.type IN ('tool_use','tool_result','tool_progress','tool_patch')
    UNION ALL
    SELECT NULL,NULL,NULL,NULL,NULL,NULL,NULL FROM fallback_budget,unindexed_budget
    WHERE NOT fallback_budget.available OR NOT unindexed_budget.available
    UNION ALL
    SELECT NULL,-1,NULL,NULL,NULL,NULL,NULL
    WHERE EXISTS (SELECT 1 FROM headers WHERE claims='{_INVALID_RELATION}')
    ORDER BY 2
"""
_ANSWER_BODIES = f"""
    SELECT {FACT_COLUMNS} FROM messages m WHERE m.session_id=? AND (? IS NULL OR m.id<=?)
    AND m.seq IN (SELECT value FROM json_each(?)) ORDER BY m.seq
"""
_TOOL_ENVELOPES: dict[str, type[RuntimeToolEnvelope]] = {
    "tool_use": RuntimeToolUseMessage,
    "tool_result": RuntimeToolResultMessage,
    "tool_progress": RuntimeToolEnvelope,
    "tool_patch": ToolPatchEnvelope,
}
_RUNTIME_MESSAGE_KINDS = frozenset((*get_args(RuntimeMessageKind), "tool_patch"))
_MESSAGE_READER = TypeAdapter(MessageRead)


def _unique_object(pairs: Iterable[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise RuntimeRecordError()
        result[key] = value
    return result


def _object_claims(pairs: list[tuple[str, Any]]) -> dict[str, list[Any]]:
    claims: dict[str, list[Any]] = {}
    for key, value in pairs:
        claims.setdefault(key, []).append(value)
    return claims


def _codex_generation_claims(
    records: list[dict[str, Any]], kind: str,
) -> tuple[list[list[str]], list[list[list[str]]]]:
    generations = []
    ambiguous = []
    for record in records:
        for source in record.get("source", []):
            if not isinstance(source, dict) or "codex" not in source.get("kind", []):
                continue
            items = source.get("item_id", [])
            if kind == "native_subagent" and items and all(isinstance(item, str) and item for item in items):
                # Card events carrying an item observe its spawn from the parent.
                # Same-card lookup still includes them after the child binds.
                continue
            components = [sorted({value for value in source.get(field, []) if isinstance(value, str) and value})
                          for field in CODEX_GENERATION_FIELDS]
            if not all(components):
                continue
            if all(len(component) == 1 for component in components):
                root, root_turn, thread, turn = (component[0] for component in components)
                # Only a child source proves a child generation.
                if root != thread:
                    generations.append([root, root_turn, thread, turn])
            else:
                # Duplicate claims can implicate a selected generation. Retain
                # the choices for checking without enumerating their product.
                ambiguous.append(components)
    return generations, ambiguous


_ScopeValue = str | int | None


@lru_cache(maxsize=1)
def _scope_field_masks(keys: str) -> tuple[dict[_ScopeValue, int], ...]:
    """Reuse the index for consecutive checks of the same selected scopes."""
    selected = json.loads(keys)
    if not selected:
        return ()
    fields: tuple[dict[_ScopeValue, int], ...] = tuple({} for _ in selected[0])
    for position, key in enumerate(selected):
        bit = 1 << position
        for field_mask, value in zip(fields, key, strict=True):
            field_mask[value] = field_mask.get(value, 0) | bit
    return fields


def runtime_scope_overlap(keys: str, claims: str) -> int:
    """Check that one selected scope matches every claimed component."""
    fields = _scope_field_masks(keys)
    if not fields:
        return 0
    possible = -1
    for field_mask, choices in zip(fields, json.loads(claims), strict=True):
        matches = 0
        for value in choices:
            matches |= field_mask.get(value, 0)
        possible &= matches
        if not possible:
            return 0
    return 1


@lru_cache(maxsize=1)
def _scoped_attempts(scopes: str) -> dict[str, set[str]]:
    by_request: dict[str, set[str]] = {}
    for request, attempt in json.loads(scopes):
        by_request.setdefault(request, set()).add(attempt)
    return by_request


def _claimed_strings(fields: dict[str, Any], key: str) -> set[str]:
    return {value for value in fields.get(key, []) if isinstance(value, str)}


def _acp_origin_claims(records: list[dict[str, Any]]) -> list[list[list[_ScopeValue]]]:
    origins = []
    for record in records:
        work_claims = record.get("work", [None])
        cards: list[_ScopeValue] = [*sorted({
            card for work in work_claims if isinstance(work, dict) for card in _claimed_strings(work, "card_id")
        })]
        if None in work_claims:
            cards.append(None)
        for source in record.get("source", []):
            if not isinstance(source, dict) or "acp" not in _claimed_strings(source, "kind"):
                continue
            components: list[list[_ScopeValue]] = [
                [*sorted(_claimed_strings(source, field))]
                for field in ACP_ORIGIN_FIELDS
            ]
            segments = source.get("child_work_segment", [None])
            segment_claims: list[_ScopeValue] = [*sorted({value for value in segments if type(value) is int})]
            if None in segments:
                segment_claims.append(None)
            components.extend((cards, segment_claims))
            if all(components):
                origins.append(components)
    return origins


def _ignore_number(_: str) -> None:
    # Numbers cannot carry request, work or provider identity.
    return None


def runtime_relation_keys(
    raw: str | bytes, kind: str | bytes, scopes: str, project_deep: int, project_acp: int,
) -> str | None:
    """Select by every claimed identity, then validate matched original bytes."""
    try:
        if project_deep:
            metadata = _project_claims(_json_text(raw), 3, bool(project_acp))
        else:
            metadata = json.loads(raw, object_pairs_hook=_object_claims,
                                  parse_int=_json_integer if project_acp else _ignore_number,
                                  parse_float=_invalid_scope_number if project_acp else _ignore_number,
                                  parse_constant=_invalid_scope_number if project_acp else _ignore_number)
    except RecursionError:
        return _DEEP_RELATION
    except (ValueError, TypeError):
        return _INVALID_RELATION
    if isinstance(kind, bytes):
        kind = kind.decode("ascii", errors="replace")
    if not isinstance(metadata, dict):
        return _INVALID_RELATION if metadata is not None or kind == "tool_patch" else None
    if "record" not in metadata and kind != "tool_patch":
        return None
    scoped_attempts = _scoped_attempts(scopes)
    request_claims = _claimed_strings(metadata, "request_id") - {""}
    attempts = _claimed_strings(metadata, "attempt_id") - {""}
    requests = request_claims & scoped_attempts.keys()
    if not request_claims and any(attempts & branch for branch in scoped_attempts.values()):
        return _INVALID_RELATION
    if not attempts and (requests or not request_claims):
        return _INVALID_RELATION
    matching = [[request, attempt] for request in requests for attempt in attempts & scoped_attempts[request]]
    if not matching:
        return None
    records = [record for record in metadata.get("record", []) if isinstance(record, dict)]
    works = [work for record in records for work in record.get("work", []) if isinstance(work, dict)]
    observations = [value for record in records for value in record.get("observation", []) if isinstance(value, dict)]
    generations, ambiguous = _codex_generation_claims(records, kind) if works else ([], [])
    claims = {
        "scopes": matching,
        "calls": sorted(_claimed_strings(metadata, "tool_call_id")),
        "cards": sorted({value for work in works for value in _claimed_strings(work, "card_id")}),
        "parents": sorted({value for work in works for value in _claimed_strings(work, "parent_card_id")}),
        "triggers": sorted({value for work in works for value in _claimed_strings(work, "trigger_tool_call_id")}
                           | {value for obs in observations for value in _claimed_strings(obs, "audit_tool_call_id")}),
        "command": any("command" in _claimed_strings(work, "kind") for work in works),
        "generations": generations,
        "ambiguous_generations": ambiguous,
    }
    if project_acp:
        claims["acp_origins"] = _acp_origin_claims(records)
    return json.dumps(claims, separators=(",", ":"))


def _finite_float(raw: str) -> float:
    number = float(raw)
    if not isfinite(number):
        raise RuntimeRecordError()
    return number


def _runtime_json(raw: str | bytes | None) -> Any:
    try:
        return json.loads(raw, object_pairs_hook=_unique_object, parse_float=_finite_float,
                          parse_constant=_finite_float) if raw is not None else None
    except RecursionError:
        raise RuntimeRecordError() from None


def runtime_tool_update_valid(content: bytes | None, inputs: bytes | None) -> int:
    """Validate a matched update's original fields without returning its bodies."""
    try:
        ToolPatchUpdate.model_validate(_runtime_json(content))
        return int(inputs is None or isinstance(_runtime_json(inputs), dict))
    except (ValueError, TypeError, RecursionError):
        return 0


def validate_typed_transcript_json(raw: bytes) -> None:
    """A restoring import assigns identities from JSON with unique members."""
    from .acp_form import validate_retained_form_numbers

    validate_retained_form_numbers(raw, _runtime_json(raw))


@dataclass(frozen=True)
class _JsonObject:
    pairs: list[tuple[str, Any]]


_INVALID_JSON_VALUE = object()
_JSON_SPACE = re.compile(r"[ \t\r\n]*")
_JSON_SCALAR = json.JSONDecoder(parse_int=_ignore_number, parse_float=_ignore_number, parse_constant=_ignore_number)


def _invalid_scope_number(_: str) -> object:
    return _INVALID_JSON_VALUE


def _json_text(raw: str | bytes) -> str:
    if isinstance(raw, bytes):
        return raw.decode(json.detect_encoding(raw), "surrogatepass")
    return raw


def _skip_json_space(raw: str, start: int) -> int:
    match = _JSON_SPACE.match(raw, start)
    assert match is not None
    return match.end()


def _json_member_start(raw: str, start: int) -> tuple[str, int]:
    if raw[start:start + 1] != '"':
        raise RuntimeRecordError()
    key, start = _JSON_SCALAR.raw_decode(raw, start)
    start = _skip_json_space(raw, start)
    if raw[start:start + 1] != ":":
        raise RuntimeRecordError()
    return key, _skip_json_space(raw, start + 1)


def _json_value_end(raw: str, start: int) -> int:
    """Find a complete value without recursively decoding its containers."""
    pending = ["value"]
    while pending:
        start = _skip_json_space(raw, start)
        token = raw[start:start + 1]
        state = pending.pop()
        if state == "value":
            if token in ("{", "["):
                end = "}" if token == "{" else "]"
                start = _skip_json_space(raw, start + 1)
                if raw[start:start + 1] == end:
                    start += 1
                else:
                    pending.extend((end, "member" if end == "}" else "value"))
            else:
                _, start = _JSON_SCALAR.raw_decode(raw, start)
        elif state == "member":
            _, start = _json_member_start(raw, start)
            pending.append("value")
        elif token == state:
            start += 1
        elif token == ",":
            start += 1
            pending.extend((state, "member" if state == "}" else "value"))
        else:
            raise RuntimeRecordError()
    return start


def _json_members(raw: str) -> Iterable[tuple[str, str]]:
    """Read immediate object fields when recursive decoding is out of depth."""
    start = _skip_json_space(raw, 0)
    if raw[start:start + 1] != "{":
        raise RuntimeRecordError()
    start = _skip_json_space(raw, start + 1)
    if raw[start:start + 1] != "}":
        while True:
            key, start = _json_member_start(raw, start)
            end = _json_value_end(raw, start)
            yield key, raw[start:end]
            start = _skip_json_space(raw, end)
            if raw[start:start + 1] != ",":
                break
            start = _skip_json_space(raw, start + 1)
    if raw[start:start + 1] != "}" or _skip_json_space(raw, start + 1) != len(raw):
        raise RuntimeRecordError()


def _project_claims(raw: str, depth: int, project_acp: bool) -> dict[str, list[Any]]:
    pairs: list[tuple[str, Any]] = []
    claim: Any
    for key, value in _json_members(raw):
        if depth > 1 and value.startswith("{"):
            claim = _project_claims(value, depth - 1, project_acp)
        elif value.startswith('"'):
            claim = _JSON_SCALAR.decode(value)
        elif project_acp and key == "child_work_segment" and value != "null":
            claim = _json_integer(value)
        else:
            claim = None if not project_acp or value == "null" else _INVALID_JSON_VALUE
        pairs.append((key, claim))
    return _object_claims(pairs)


def _json_integer(raw: str) -> int | object:
    try:
        return int(raw)
    except ValueError:
        # Keep number conversion failure local to the field that owns it.
        return _INVALID_JSON_VALUE


def _validate_json_value(value: Any, *, containers_left: int | None = None) -> Any:
    if not isinstance(value, (_JsonObject, list)):
        if value is _INVALID_JSON_VALUE or isinstance(value, float) and not isfinite(value):
            raise RuntimeRecordError()
        return value
    if containers_left == 0:
        raise RuntimeRecordError()
    remaining = containers_left - 1 if containers_left is not None else None
    if isinstance(value, _JsonObject):
        return {key: _validate_json_value(child, containers_left=remaining)
                for key, child in _unique_object(value.pairs).items()}
    return [_validate_json_value(child, containers_left=remaining) for child in value]


def _terminal_json(raw: str | bytes | None, *, versioned: bool) -> tuple[bool, dict[str, Any]]:
    """Identify the record and check the outcome independently of its answer."""
    try:
        value = json.loads(raw, object_pairs_hook=_JsonObject, parse_int=_json_integer) if raw is not None else None
    except RecursionError:
        assert raw is not None
        pairs = []
        for key, field in _json_members(_json_text(raw)):
            if key == "final_answer":
                if not versioned and field.startswith("{"):
                    versioned = any(name == "version" for name, _ in _json_members(field))
                pairs.append((key, _INVALID_JSON_VALUE))
            else:
                pairs.append((key, json.loads(field, object_pairs_hook=_JsonObject, parse_int=_json_integer)))
        value = _JsonObject(pairs)
    if not isinstance(value, _JsonObject):
        raise RuntimeRecordError()
    versioned = versioned or any(
        key == "final_answer" and isinstance(child, _JsonObject) and any(name == "version" for name, _ in child.pairs)
        for key, child in value.pairs
    )
    fields: dict[str, Any] = {}
    for key, child in value.pairs:
        if not versioned and key not in TurnOutcome.model_fields:
            continue
        try:
            if key in fields:
                raise RuntimeRecordError()
            if key == "final_answer" and not versioned and isinstance(child, _JsonObject):
                # Legacy references ignore extension fields. Only the
                # fields used by the original reference model carry evidence.
                child = _JsonObject([(name, field) for name, field in child.pairs if name in FinalAnswerRef.model_fields])
            fields[key] = _validate_json_value(child, containers_left=2 if key == "final_answer" else None)
        except RuntimeRecordError:
            if key != "final_answer":
                raise
            fields[key] = _INVALID_JSON_VALUE
    return versioned, fields


def _runtime_marker(
    kind: str, content: str | bytes | None, metadata: str | bytes | None,
) -> tuple[bool, Any, Any]:
    if kind == "tool_patch":
        return True, None, None
    source = json.loads(metadata) if metadata else None
    if has_versioned_record(kind, None, source):
        return True, None, source
    if kind == "result" and content is not None:
        versioned = False

        def result_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            nonlocal versioned
            # Objects are delivered inside-out. For an object result the last
            # call sees its top-level keys, even if one is repeated.
            versioned = any(key == "final_answer" and isinstance(value, dict) and "version" in value
                            for key, value in pairs)
            return dict(pairs)

        body = json.loads(content, object_pairs_hook=result_fields)
        return isinstance(body, dict) and versioned, body, source
    return False, None, source


def decode_message_runtime_fields(
    kind: str, content: str | None, metadata: str | None, inputs: str | None,
    *, terminal_request_id: str | None = None,
) -> tuple[Any, Any, Any]:
    """Keep legacy JSON decoding and require unambiguous JSON for new records."""
    versioned, body, source = _runtime_marker(kind, content, metadata)
    if versioned:
        return _runtime_json(content), _runtime_json(metadata), _runtime_json(inputs)
    if kind != "result" and content is not None:
        body = json.loads(content)
    fields = (decode_terminal_input(inputs, terminal_request_id=terminal_request_id) if kind == "result"
              else json.loads(inputs) if inputs is not None else None)
    if kind == "result" and (has_native_response_evidence(fields) or claims_acp_resume_exit(kind, terminal_request_id, fields)):
        return _runtime_json(content), _runtime_json(metadata), fields
    return body, source, fields


def decode_terminal_input(raw: str | bytes | None, *, terminal_request_id: str | None = None) -> Any:
    if raw is None:
        return None
    fields = json.loads(raw, object_pairs_hook=_JsonObject)
    if not isinstance(fields, _JsonObject):
        return json.loads(raw) if isinstance(fields, list) else fields
    marked = any(
        key == "native_response_evidence" and isinstance(value, _JsonObject)
        and any(name == "version" for name, _ in value.pairs)
        for key, value in fields.pairs
    )
    if not marked:
        exits = [value for key, value in fields.pairs if key == "acp_resume_exit"]
        if exits and terminal_request_id is not None:
            marked = True
        elif exits:
            marked = any(
                _contains_acp_exit_claim(value, ("root_session_id", "connection_generation", "rpc_id"), versioned=True)
                for value in exits
            ) and any(
                key == "attempt_context" and _contains_acp_exit_claim(value, ("request_id", "attempt_id"))
                for key, value in fields.pairs
            )
    # Keep the legacy JSON reader's behavior for ordinary extensions.
    return _validate_json_value(fields) if marked else json.loads(raw)


def _contains_acp_exit_claim(value: object, keys: tuple[str, ...], *, versioned: bool = False) -> bool:
    if not isinstance(value, _JsonObject):
        return False
    if versioned and not any(name == "version" and type(field) is int and field == 1 for name, field in value.pairs):
        return False
    declared = {name for name, field in value.pairs if isinstance(field, str) and field}
    return all(key in declared for key in keys)


def is_versioned_fact_row(row: Any) -> bool:
    return is_versioned_runtime_fields(row[2], row[3], row[4])


def is_versioned_runtime_fields(kind: str, content: str | bytes | None, metadata: str | bytes | None) -> bool:
    try:
        return _runtime_marker(kind, content, metadata)[0]
    except RecursionError:
        raise RuntimeRecordError() from None


def _fact_with_content(row: Any, content: Any) -> dict[str, Any]:
    return {
        "seq": row[0], "role": row[1], "type": row[2], "content": content,
        "runtime_metadata": _runtime_json(row[4]),
        "tool_input": _runtime_json(row[5]), "terminal_request_id": row[6],
    }


def runtime_fact_row(row: Any) -> dict[str, Any]:
    try:
        return _fact_with_content(row, _runtime_json(row[3]))
    except (ValueError, TypeError, RecursionError):
        raise RuntimeRecordError() from None


def read_saved_terminal(row: Any, backend: str) -> VersionedTerminal | dict[str, Any]:
    """Decode a saved outcome outside the database transaction."""
    seq, role, kind, raw, metadata, inputs, terminal, cost = row
    source = json.loads(metadata) if metadata else None
    versioned, content = _terminal_json(raw, versioned=has_versioned_record(kind, None, source))
    if versioned:
        return inspect_runtime_terminal(_fact_with_content(row, content), backend)
    fields = decode_terminal_input(inputs, terminal_request_id=terminal)
    if claims_acp_resume_exit(kind, terminal, fields):
        content = _runtime_json(raw)
    if has_native_response_evidence(fields):
        record = {**_fact_with_content(row, _runtime_json(raw)), "cost": cost}
        validate_native_response_terminal(record, backend)
        return record
    return {"seq": seq, "role": role, "type": kind, "content": content, "runtime_metadata": source,
            "tool_input": fields, "terminal_request_id": terminal, "cost": cost}


def saved_terminal_outcome(row: Any, backend: str) -> dict[str, Any] | None:
    terminal = read_saved_terminal(row, backend)
    content = terminal.outcome.model_dump() if isinstance(terminal, VersionedTerminal) else terminal["content"]
    return content if isinstance(content, dict) else None


@dataclass(frozen=True)
class RuntimeFact:
    seq: int
    kind: str
    metadata: RuntimeMetadata
    record: RuntimeRecord
    patch_mode: Literal["update", "snapshot"] | None
    answer: VersionedFinalAnswerRef | None
    work_subject: tuple[str, ...] | None
    work_parent: str | None
    codex_spawn: tuple[str, str, str] | None
    command_delta: AcpCommandDelta | None = None

    def scope(self, identity: str) -> tuple[str, str, str]:
        return self.metadata.request_id, self.metadata.attempt_id, identity

    def is_call_anchor(self) -> bool:
        return self.kind in {"tool_use", "tool_result"} or self.patch_mode == "snapshot"


@dataclass(frozen=True)
class VersionedTerminal:
    fact: RuntimeFact
    outcome: VersionedTurnOutcome
    invalid_reference: bool = False


def _inspect_identity(
    row: Mapping[str, Any], backend: str, *, metadata: RuntimeMetadata | None = None,
) -> RuntimeFact:
    seq, kind, role = row["seq"], row["type"], row["role"]
    if metadata is None:
        envelope = _TOOL_ENVELOPES.get(kind)
        if envelope is not None:
            metadata = envelope.model_validate(row).runtime_metadata
        else:
            codec = RuntimeTerminalMetadata if kind == "result" else RuntimeMetadata
            metadata = codec.model_validate(row["runtime_metadata"])
    record = metadata.record
    if record is None or record.backend != backend or type(seq) is not int or seq < 0 or kind not in _RUNTIME_MESSAGE_KINDS:
        raise RuntimeRecordError()
    if record.text_purpose is not None and (kind != "text" or role != "assistant"):
        raise RuntimeRecordError()
    if kind == "tool_progress" and (role != "tool" or not metadata.tool_call_id or metadata.receipt is not None):
        raise RuntimeRecordError()
    if ((row.get("tool_input") is not None and not isinstance(row["tool_input"], dict))
            or role not in {"system", "user", "tool", "assistant"}):
        raise RuntimeRecordError()
    subject = child_key(record.source)
    parent = _parent_id(record.source)
    if kind == "native_subagent":
        subject, parent = _card_subject(record, row)
    elif record.observation is not None:
        raise RuntimeRecordError()
    if kind == "result" and role != "system":
        raise RuntimeRecordError()
    if record.work is not None and kind != "native_subagent" and subject is None:
        raise RuntimeRecordError()
    source = record.source
    spawn = ((source.thread_id, source.turn_id, source.item_id)
             if isinstance(source, CodexRecordSource) and source.item_id and subject is not None and len(subject) == 1
             else None)
    return RuntimeFact(seq, kind, metadata, record, None, None, subject, parent, spawn)


def inspect_runtime_fact(row: Mapping[str, Any], backend: str, *, validate_resume_exit: bool = False) -> RuntimeFact:
    """Validate the complete row when reading it or inspecting retained storage."""
    if row["type"] == "result":
        terminal = inspect_runtime_terminal(row, backend)
        if terminal.invalid_reference:
            raise RuntimeRecordError()
        if validate_resume_exit:
            validate_acp_resume_exit_terminal(row, backend, parsed=terminal)
        return terminal.fact
    try:
        if row["type"] == "tool_patch":
            patch = ToolPatchMessage.model_validate(row)
            fact = _inspect_identity(row, backend, metadata=patch.runtime_metadata)
            fact = replace(fact, patch_mode=patch.content.mode)
        elif row["type"] == "native_compaction":
            compaction = RuntimeCompactionMessage.model_validate(row)
            fact = _inspect_identity(row, backend, metadata=compaction.runtime_metadata)
        else:
            fact = _inspect_identity(row, backend)
        if fact.record.text_purpose is not None and not isinstance(row["content"], str):
            raise RuntimeRecordError()
        if (isinstance(fact.record.source, AcpRecordSource) and fact.record.source.connection_generation is not None
                and fact.metadata.receipt is None and fact.kind in {"tool_use", "tool_patch", "tool_result"}):
            fact = replace(fact, command_delta=acp_command_delta(fact.kind, row.get("tool_name"), row.get("content"),
                                                                 row.get("tool_input"), row.get("is_error")))
        return fact
    except ValidationError:
        raise RuntimeRecordError() from None


def runtime_acp_command_delta(
    seq: int, role: str, kind: str, name: bytes | None, content: bytes | None,
    inputs: bytes | None, is_error: int | None, metadata: bytes,
) -> str | None:
    # Validate the complete audit shape in SQLite's reader, then send only
    # its bounded evidence fields to the off-page history index.
    try:
        fact = inspect_runtime_fact({
            "seq": seq, "role": role, "type": kind, "tool_name": name.decode("utf-8") if name is not None else None,
            "content": _runtime_json(content), "tool_input": _runtime_json(inputs),
            "is_error": bool(is_error) if is_error is not None else None,
            "runtime_metadata": _runtime_json(metadata),
        }, "antigravity-cli")
        if fact.command_delta is None:
            return None
        return json.dumps((fact.patch_mode, fact.command_delta), separators=(",", ":"))
    except (TypeError, ValueError, RecursionError):
        # SQL NULL means the valid row contributes no command evidence.
        return "null"


def inspect_runtime_relation(row: Any, backend: str) -> RuntimeFact:
    """Validate only identity for card members, and full JSON for actual anchors."""
    seq, role, kind, metadata, read_payload, inputs, content, command_evidence = row
    try:
        fields = {"seq": seq, "role": role, "type": kind, "runtime_metadata": _runtime_json(metadata)}
        if read_payload:
            fact = inspect_runtime_fact({**fields, "tool_input": _runtime_json(inputs),
                                         "content": _runtime_json(content)}, backend)
        else:
            fact = _inspect_identity(fields, backend)
        if command_evidence is not None:
            proof = json.loads(command_evidence)
            if proof is None:
                raise RuntimeRecordError()
            patch_mode, delta = proof
            return replace(fact, patch_mode=patch_mode, command_delta=delta)
        return replace(fact, command_delta=None)
    except (ValueError, TypeError):
        raise RuntimeRecordError() from None


def inspect_runtime_terminal(row: Mapping[str, Any], backend: str) -> VersionedTerminal:
    """Prove the saved outcome before checking its independently stored answer."""
    content = row["content"]
    if row["type"] != "result" or not isinstance(content, dict) or content.get("kind") != "outcome":
        raise RuntimeRecordError()
    raw_answer = content.get("final_answer")
    try:
        fact = _inspect_identity(row, backend)
        metadata = fact.metadata
        outcome = VersionedTurnOutcome.model_validate({key: value for key, value in content.items() if key != "final_answer"})
        payload = _TERMINAL_INPUT.validate_python(row.get("tool_input"))
        context = payload["attempt_context"]
    except ValidationError:
        raise RuntimeRecordError() from None
    if (row.get("terminal_request_id") != outcome.request_id or outcome.request_id != metadata.request_id
            or context["request_id"] != outcome.request_id or context["attempt_id"] != metadata.attempt_id):
        raise RuntimeRecordError()
    validate_native_response_terminal(row, backend, outcome=outcome, context=context)
    if raw_answer is None:
        if "final_answer" in content:
            outcome = outcome.model_copy(update={"final_answer": None})
        return VersionedTerminal(fact, outcome)
    try:
        answer = VersionedFinalAnswerRef.model_validate(raw_answer)
    except ValidationError:
        return VersionedTerminal(fact, outcome, invalid_reference=True)
    if (outcome.operation != "message" or answer.attempt_id != metadata.attempt_id
            or not matches_answer_source(answer.source, fact.record.source)
            or any(body_seq >= row["seq"] for body_seq in answer.message_seqs)):
        return VersionedTerminal(fact, outcome, invalid_reference=True)
    return VersionedTerminal(replace(fact, answer=answer), outcome.model_copy(update={"final_answer": answer}))


def _has_acp_exit_identity(fields: object, keys: tuple[str, ...]) -> bool:
    return isinstance(fields, dict) and all(isinstance(value := fields.get(key), str) and value for key in keys)


def _is_acp_exit_declaration(proof: object) -> bool:
    return (isinstance(proof, dict) and type(proof.get("version")) is int and proof["version"] == 1
            and _has_acp_exit_identity(proof, ("root_session_id", "connection_generation", "rpc_id")))


def claims_acp_resume_exit(kind: str, request_id: str | None, fields: object) -> bool:
    """An unbound extension needs the exit record's marker and attempt identity."""
    if not isinstance(fields, dict) or "acp_resume_exit" not in fields:
        return False
    proof, context = fields["acp_resume_exit"], fields.get("attempt_context")
    return request_id is not None or (
        kind == "result" and _is_acp_exit_declaration(proof)
        and _has_acp_exit_identity(context, ("request_id", "attempt_id"))
    )


def inspect_legacy_turn_outcome(content: object) -> TurnOutcome:
    """Read the business outcome independently of the saved answer reference."""
    if not isinstance(content, dict):
        raise RuntimeRecordError()
    try:
        return TurnOutcome.model_validate({key: value for key, value in content.items() if key != "final_answer"})
    except ValidationError:
        raise RuntimeRecordError() from None


def matches_acp_terminal_source(
    source: RecordSource, root: str | None, rpc: str | None, connection: str | None,
) -> bool:
    return (isinstance(source, AcpRecordSource) and source.session_id == source.root_session_id == root
            and source.input_group_id == rpc and source.connection_generation in (None, connection))


def validate_acp_resume_exit_terminal(
    row: Mapping[str, Any], backend: str, *, parsed: VersionedTerminal | None = None,
) -> AcpResumeExit | None:
    fields = row.get("tool_input")
    request_id = row.get("terminal_request_id")
    if not claims_acp_resume_exit(row["type"], request_id, fields):
        return None
    assert isinstance(fields, dict)
    content = row["content"]
    if (backend != "antigravity-cli" or row["type"] != "result" or row["role"] != "system"
            or request_id is None or not isinstance(content, dict) or content.get("kind") != "outcome"):
        raise RuntimeRecordError()
    if parsed is None and has_versioned_record(row["type"], content, row.get("runtime_metadata")):
        parsed = inspect_runtime_terminal(row, backend)
    outcome = parsed.outcome if parsed is not None else inspect_legacy_turn_outcome(content)
    try:
        context = _TERMINAL_INPUT.validate_python(fields)["attempt_context"]
        evidence = AcpResumeExit.model_validate(fields["acp_resume_exit"])
    except ValidationError:
        raise RuntimeRecordError() from None
    if (outcome.request_id != request_id or context["request_id"] != request_id
            or outcome.native_stop_reason not in (None, evidence.stop_reason)
            or request_id in (evidence.steer_writes or {}) or evidence.steer_tail is not None and (
                evidence.steer_tail.input_id == request_id or evidence.steer_tail.rpc_id == evidence.rpc_id
            )):
        raise RuntimeRecordError()
    if parsed is not None and not matches_acp_terminal_source(
        parsed.fact.record.source, evidence.root_session_id, evidence.rpc_id, evidence.connection_generation,
    ):
        raise RuntimeRecordError()
    return evidence


def matches_acp_exit_input(
    evidence: AcpResumeExit, item: AcpNativeInputEvidence, owner: str, attempt: str,
    *, allow_missing_response: bool = False,
) -> bool:
    """Compare the saved opening or selected steer against its own RPC response."""
    if (item.attempt_id != attempt or (item.thread_id, item.connection_generation)
            != (evidence.root_session_id, evidence.connection_generation)):
        return False
    tail = evidence.steer_tail
    if item.kind == "steer":
        return (tail is not None and item.owner_request_id == owner
                and (item.input_id, item.rpc_id, item.write_order) == (tail.input_id, tail.rpc_id, tail.write_order)
                and item.stop_reason == evidence.stop_reason and item.response_error_code is None)
    opening_reason = tail.opening_stop_reason if tail is not None else evidence.stop_reason
    if item.input_id != owner or item.rpc_id != evidence.rpc_id or item.state not in {"accepted", "unknown"}:
        return False
    if item.has_response:
        return item.stop_reason == opening_reason and item.response_error_code is None
    return tail is None and item.state == "unknown" and allow_missing_response


def acp_exit_steer_groups(*, current_history_only: bool = False) -> str:
    """Collect bound steers once. Openings use the unique submission key."""
    scope = """
        session_id=:session AND execution_owner IN (SELECT terminal_request_id FROM current_acp_exits)
    """ if current_history_only else """
        session_id IN (SELECT id FROM sessions WHERE backend='antigravity-cli')
    """
    return f"""
        SELECT session_id,execution_owner,max(member_count) AS member_count,max(member_bytes) AS member_bytes,
            json_group_array(json_array(request_id,native_inputs)) FILTER (
                WHERE NOT :bounded OR (member_count<256 AND member_bytes<=262144)
            ) AS inputs
        FROM (
            SELECT session_id,execution_owner,request_id,native_inputs,
                count(*) OVER members AS member_count,
                sum(length(CAST(native_inputs AS BLOB))) OVER members AS member_bytes
            FROM client_submissions
            WHERE {scope} AND execution_owner IS NOT NULL AND execution_owner<>request_id
            WINDOW members AS (PARTITION BY session_id,execution_owner)
        )
        GROUP BY session_id,execution_owner
    """


ACP_EXIT_JOIN_INPUTS = """
    LEFT JOIN client_submissions opening ON opening.session_id=m.session_id AND opening.request_id=m.terminal_request_id
    LEFT JOIN acp_steers steers ON steers.session_id=m.session_id AND steers.execution_owner=m.terminal_request_id
"""


class AcpExitOpeningMissing(RuntimeRecordError):
    """The exit lacks its original opening or its matching response."""


def is_legacy_acp_stop(exit: AcpResumeExit, outcome: Mapping[str, Any]) -> bool:
    return (exit.owner_session_id is None and exit.steer_writes is None and exit.stop_reason == "cancelled"
            and outcome.get("status") == "interrupted" and outcome.get("code") == "interrupted")


def validate_acp_exit_group(
    exit: AcpResumeExit, terminal: Mapping[str, Any], session_id: str, opening: str | None, steers: str | None,
) -> None:
    from .submission_models import AcpNativeInputEvidence

    if exit.owner_session_id not in (None, session_id):
        raise RuntimeRecordError()
    owner = terminal["terminal_request_id"]
    attempt = terminal["tool_input"]["attempt_context"]["attempt_id"]
    outcome = terminal["content"]
    # Legacy Stop may have saved the correlated cancellation only on the
    # terminal. A failed proof write can likewise leave just the send marker.
    proof_write_failed = (
        outcome.get("recording_integrity") == "incomplete"
        and outcome.get("recording_issues", {}).get("native_input_recording_failed", 0) > 0
    )
    allow_missing_response = proof_write_failed or is_legacy_acp_stop(exit, outcome)
    writes = exit.steer_writes or {}
    if opening is None or not any(
        item.kind != "steer" and matches_acp_exit_input(
            exit, item, owner, attempt, allow_missing_response=allow_missing_response,
        )
        for item in (AcpNativeInputEvidence.model_validate(value) for value in json.loads(opening))
    ):
        raise AcpExitOpeningMissing()
    saved: dict[str, AcpNativeInputEvidence] = {}
    rpc_ids = {exit.rpc_id}
    for request, raw in json.loads(steers or "[]"):
        for value in json.loads(raw):
            item = AcpNativeInputEvidence.model_validate(value)
            if item.kind != "steer" or (item.owner_request_id, item.attempt_id) != (owner, attempt):
                continue
            if request not in writes:
                if item.has_response:
                    raise RuntimeRecordError()
                continue
            if (item.input_id != request or item.write_order != writes[request] or item.rpc_id is None
                    or item.rpc_id in rpc_ids or request in saved or item.state == "not_sent"
                    or item.state == "rejected" and not item.has_response
                    or (item.thread_id, item.connection_generation) != (exit.root_session_id, exit.connection_generation)):
                raise RuntimeRecordError()
            rpc_ids.add(item.rpc_id)
            saved[request] = item
    if writes.keys() != saved.keys():
        raise RuntimeRecordError()
    tail_id = max(
        (request for request, item in saved.items() if not item.is_dispatcher_rejection),
        key=writes.__getitem__, default=None,
    )
    if tail_id is None:
        if exit.steer_tail is not None:
            raise RuntimeRecordError()
    else:
        tail = saved[tail_id]
        if tail.state != "accepted" or not matches_acp_exit_input(exit, tail, owner, attempt):
            raise RuntimeRecordError()


def has_native_response_evidence(inputs: object) -> bool:
    evidence = inputs.get("native_response_evidence") if isinstance(inputs, dict) else None
    return _native_response_version_marked(evidence)


def _native_response_version_marked(evidence: object) -> bool:
    return isinstance(evidence, dict) and "version" in evidence


def validate_native_response_terminal(
    row: Mapping[str, Any], backend: str, *, outcome: VersionedTurnOutcome | None = None,
    context: RuntimeAttemptContext | None = None,
) -> None:
    inputs = row.get("tool_input")
    if not isinstance(inputs, dict) or not has_native_response_evidence(inputs):
        return
    content = row["content"]
    if not isinstance(content, dict):
        raise RuntimeRecordError()
    try:
        evidence = NativeResponseEvidence.model_validate(inputs["native_response_evidence"])
        if context is None:
            context = _TERMINAL_INPUT.validate_python(inputs)["attempt_context"]
        if outcome is None:
            outcome = VersionedTurnOutcome.model_validate({key: value for key, value in content.items() if key != "final_answer"})
    except ValidationError:
        raise RuntimeRecordError() from None
    request, attempt = context["request_id"], context["attempt_id"]
    if (backend != "antigravity-cli" or row["type"] != "result" or row["role"] != "system"
            or outcome.operation != "message" or row.get("terminal_request_id") != request or outcome.request_id != request):
        raise RuntimeRecordError()
    replies_by_attempt = {attempt: evidence.current}
    for original in evidence.prior:
        if original.request_id != request or original.attempt_id in replies_by_attempt:
            raise RuntimeRecordError()
        replies_by_attempt[original.attempt_id] = original.replies
    generations: set[str] = set()
    for attempt_id, replies in replies_by_attempt.items():
        if not replies:
            continue
        generation = replies[0].connection_generation
        numeric_ids = [reply.rpc_id for reply in replies if isinstance(reply.rpc_id, int)]
        if (generation in generations or len({reply.rpc_key for reply in replies}) != len(replies)
                or len(set(numeric_ids)) != len(numeric_ids)
                or any(reply.attempt_id != attempt_id or reply.connection_generation != generation for reply in replies)):
            raise RuntimeRecordError()
        generations.add(generation)


def answer_fragments(
    terminal: RuntimeFact, rows: Iterable[Mapping[str, Any]],
) -> tuple[str, ...]:
    answer = terminal.answer
    if answer is None:
        raise RuntimeRecordError()
    by_seq = list(rows)
    if [row.get("seq") for row in by_seq] != answer.message_seqs:
        raise RuntimeRecordError()
    _check_answer_bodies(terminal, (inspect_runtime_fact(row, terminal.record.backend) for row in by_seq))
    return tuple(row["content"] for row in by_seq)


def _check_answer_bodies(terminal: RuntimeFact, bodies: Iterable[RuntimeFact | None]) -> None:
    answer = terminal.answer
    assert answer is not None
    codex_items: set[str] = set()
    for body in bodies:
        if (body is None or body.metadata.request_id != terminal.metadata.request_id
                or body.metadata.attempt_id != answer.attempt_id or body.record.text_purpose != "final_answer"
                or not matches_answer_source(body.record.source, answer.source)):
            raise RuntimeRecordError()
        if isinstance(source := body.record.source, CodexRecordSource):
            if source.item_id is None or source.item_id in codex_items:
                raise RuntimeRecordError()
            codex_items.add(source.item_id)


def answer_bodies_query(
    session_id: str, seqs: Iterable[int], through_id: int | None = None,
) -> tuple[str, tuple[Any, ...]]:
    return _ANSWER_BODIES, (session_id, through_id, through_id, json.dumps(sorted(set(seqs))))


_RelationKey = tuple[str, str, str]
SavedToolContext = dict[_RelationKey, list[MessageRead]]
_CodexGeneration = tuple[str, str, str, str, str, str]


def related_facts_query(
    session_id: str, facts: list[RuntimeFact], through_id: int | None,
) -> tuple[str, dict[str, Any]] | None:
    cards = {fact.scope(work.card_id) for fact in facts if (work := fact.record.work) is not None}
    calls = {fact.scope(call) for fact in facts
             if fact.kind in _TOOL_ENVELOPES and (call := fact.metadata.tool_call_id) is not None}
    if not cards and not calls:
        return None
    scopes = json.dumps(sorted({(request, attempt) for request, attempt, _ in cards | calls}))
    return _RELATED_FACTS, {
        "cards": json.dumps(sorted(cards)), "calls": json.dumps(sorted(calls)), "scopes": scopes,
        "session": session_id, "through_id": through_id, "page_seqs": json.dumps([fact.seq for fact in facts]),
    }


def unbound_invocation_scope(message: MessageContent) -> _RelationKey | None:
    metadata = message.runtime_metadata
    inputs = message.tool_input or {}
    call = inputs.get("tool_call_id")
    if (message.type == "native_subagent" and message.role == "system" and message.seq is not None
            and metadata is not None and metadata.native is None and metadata.record is None
            and isinstance(call, str) and call and call == inputs.get("card_id") == inputs.get("task_id")
            and inputs.get("native_thread_id") is None):
        return metadata.request_id, metadata.attempt_id, call
    return None


def acp_invocation_tools_query(
    session_id: str, cards: dict[_RelationKey, list[int]], through_id: int | None,
) -> tuple[str, dict[str, Any]]:
    scopes = json.dumps(sorted({(request, attempt) for request, attempt, _ in cards}))
    return _ACP_INVOCATION_TOOLS, {
        "calls": json.dumps(sorted(cards)), "scopes": scopes, "session": session_id, "through_id": through_id,
        "before_seq": max(max(seqs) for seqs in cards.values()),
    }


def _acp_invocation_tool(raw: Any, scope: _RelationKey) -> tuple[RuntimeFact, bool, str | None]:
    seq, role, kind, metadata, name, patch_fields = raw[1:]
    fact = _inspect_identity({"seq": seq, "role": role, "type": kind, "runtime_metadata": _runtime_json(metadata)},
                             "antigravity-cli")
    source = fact.record.source
    if (fact.scope(fact.metadata.tool_call_id or "") != scope or not isinstance(source, AcpRecordSource)
            or source.session_id != source.root_session_id or fact.record.work is not None):
        raise RuntimeRecordError()
    if kind != "tool_patch":
        return fact, kind == "tool_use", name
    fields = _unique_object((key, (value_type, value)) for key, value_type, value in _runtime_json(patch_fields) or ())
    mode = fields.get("mode")
    if (mode not in (("text", "update"), ("text", "snapshot")) or len(fields) < 2
            or fields.keys() - {"mode", "name", "raw_input", "raw_output", "content"}
            or ("content" in fields and fields["content"][0] != "array")):
        raise RuntimeRecordError()
    name_type, name = fields.get("name", (None, None))
    if ((mode[1] == "snapshot" and name_type != "text") or name_type not in (None, "text", "null")
            or (name_type == "text" and not name)):
        raise RuntimeRecordError()
    return replace(fact, patch_mode="snapshot" if mode[1] == "snapshot" else "update"), "name" in fields, name


def proved_acp_invocation_cards(rows: Iterable[Any], cards: dict[_RelationKey, list[int]]) -> set[int]:
    by_slot: dict[int, list[Any]] = {}
    for raw in rows:
        if raw[0] is None and raw[1] == -1:
            raise RuntimeRecordError()
        if raw[1] is None:
            return set()  # The shared relation scan exhausted its bounded fallback.
        by_slot.setdefault(raw[0], []).append(raw)
    proved: set[int] = set()
    for slot, scope in enumerate(sorted(cards)):
        history = RuntimeHistory()
        name = None
        pending = iter(by_slot.get(slot, ()))
        tool = next(pending, None)
        try:
            for seq in sorted(cards[scope]):
                while tool is not None and tool[1] < seq:
                    fact, named, new_name = _acp_invocation_tool(tool, scope)
                    history.add(fact)
                    history.check((fact,))
                    if named:
                        name = new_name
                    tool = next(pending, None)
                if is_acp_subagent_invocation(name):
                    proved.add(seq)
        except (ValueError, TypeError):
            # The proved prefix and other calls retain their own evidence.
            continue
    return proved


def _card_subject(record: RuntimeRecord, row: Mapping[str, Any]) -> tuple[tuple[str, ...] | None, str | None]:
    if row["role"] != "system" or record.work is None:
        raise RuntimeRecordError()
    data = row.get("tool_input") or {}
    source = record.source
    facts: dict[str, object] = {
        "card_id": record.work.card_id, "parent_card_id": record.work.parent_card_id,
        "tool_call_id": record.work.trigger_tool_call_id,
    }
    if record.observation is not None:
        facts.update(status=record.observation.status, stop_reason=record.observation.stop_reason)
        facts.update(record.observation.presentation or {})
    if any(data.get(key) is not None and data[key] != expected for key, expected in facts.items()):
        raise RuntimeRecordError()
    thread, turn, parent = (data.get(key) for key in ("native_thread_id", "native_turn_id", "parent_thread_id"))
    if not isinstance(source, CodexRecordSource):
        if any(value is not None for value in (thread, turn, parent)):
            raise RuntimeRecordError()
        if record.work.kind == "command":
            if not isinstance(source, AcpRecordSource):
                raise RuntimeRecordError()
            return None, source.session_id if record.work.parent_card_id is not None else None
        return child_key(source), _parent_id(source)

    # Spawn observations come from the parent item and carry a known child
    # thread. The child turn arrives only with the later child observation.
    if source.item_id is not None:
        try:
            pending = _PENDING_WORK_INPUT.validate_python(data)
        except ValidationError:
            raise RuntimeRecordError() from None
        thread = pending["native_thread_id"]
        if thread in (source.root_thread_id, source.thread_id) or pending["parent_thread_id"] != source.thread_id:
            raise RuntimeRecordError()
        return (thread,), source.thread_id
    if (thread not in (None, source.thread_id) or thread == source.root_thread_id or turn not in (None, source.turn_id)
            or parent not in (None, source.parent_thread_id)):
        raise RuntimeRecordError()
    return child_key(source), source.parent_thread_id


def _parent_id(source: RecordSource) -> str | None:
    if isinstance(source, CodexRecordSource):
        return source.parent_thread_id
    if isinstance(source, ClaudeRecordSource):
        return source.parent_agent_id
    if isinstance(source, AcpRecordSource):
        return source.parent_session_id
    return None


def _work_root(root: tuple[str, ...]) -> tuple[str, ...]:
    return root[:2] if root[0] == "acp" else root


@dataclass
class _CallAnchors:
    source: ToolSourceKey
    first_seq: int
    opening_seq: int | None = None
    result_seq: int | None = None
    conflicting: bool = False
    command_deltas: list[tuple[int, AcpCommandDelta]] = field(default_factory=list)

    def valid(self) -> bool:
        return not self.conflicting and self.opening_seq == self.first_seq


@dataclass
class _WorkAnchors:
    ref: NativeWorkRef
    root: tuple[str, ...]
    first_card: int | None = None
    native_subjects: set[str] = field(default_factory=set)
    children: set[tuple[str, ...]] = field(default_factory=set)
    native_parents: set[str] = field(default_factory=set)
    codex_spawns: set[tuple[str, str, str]] = field(default_factory=set)
    codex_generations: set[_CodexGeneration] = field(default_factory=set)
    command_source: ToolSourceKey | None = None
    command_observations: dict[int, NativeWorkObservation] = field(default_factory=dict)
    conflicting: bool = False

    def valid_card(self) -> bool:
        return (self.first_card is not None and not self.conflicting
                and len(self.native_subjects) <= 1 and len(self.children) <= 1
                and len(self.native_parents) <= 1 and len(self.codex_spawns) <= 1)


@dataclass(frozen=True)
class _CommandQuery:
    origin: tuple[str, str, ToolSourceKey]
    opening: int
    association_seq: int
    launch_opening: int | None
    command_id: str


def command_launch_facts_query(
    session_id: str, queries: list[_CommandQuery], through_id: int | None,
) -> tuple[str, dict[str, Any]] | None:
    if not queries:
        return None
    windows = []
    for query in queries:
        request, attempt, scope = query.origin
        native_root, input_group = scope.root[1:]
        session = scope.child[0] if scope.child is not None else native_root
        origin = (native_root, session, input_group, scope.connection_generation, scope.card, scope.child_work_segment)
        lower = -1 if query.launch_opening is None else query.launch_opening
        windows.append((request, attempt, origin, lower, query.opening, query.association_seq))
    scopes = json.dumps(sorted({query.origin[:2] for query in queries}))
    return _COMMAND_LAUNCH_FACTS, {
        "windows": json.dumps(windows, separators=(",", ":")), "scopes": scopes,
        "session": session_id, "through_id": through_id,
    }


def previous_acp_delegation_query(
    session_id: str, native_id: str, work: set[tuple[str, str]], *, handoff_input: str,
) -> tuple[str, dict[str, Any]]:
    return f"""
        WITH handoff AS MATERIALIZED (
            SELECT max(messages.seq) AS opening
            FROM messages JOIN client_submissions h ON h.session_id=messages.session_id
              AND h.request_id=CASE WHEN json_valid(messages.tool_input)
                  THEN json_extract(messages.tool_input,'$.request_context.request_id') END
            WHERE messages.session_id=:session AND {handoff_input}
              AND CASE WHEN json_valid(h.payload) THEN json_extract(h.payload,'$.fresh_native_id')=:native END
              AND h.delivery_state='confirmed' AND EXISTS (
                SELECT 1 FROM json_each(h.native_inputs) n
                WHERE CASE WHEN n.type='object' THEN json_extract(n.value,'$.transport')='antigravity-acp'
                  AND json_extract(n.value,'$.kind')='start'
                  AND json_extract(n.value,'$.state')='accepted'
                  AND json_extract(n.value,'$.thread_id')=:native
                  AND json_extract(n.value,'$.input_id')=h.request_id END
              )
        ), tools AS MATERIALIZED (
            SELECT m.seq,
                json_extract(m.runtime_metadata,'$.request_id') AS request,
                json_extract(m.runtime_metadata,'$.attempt_id') AS attempt
            FROM handoff CROSS JOIN messages m
            WHERE m.session_id=:session AND m.seq<handoff.opening AND m.type='tool_result'
              AND CASE WHEN json_valid(m.runtime_metadata) THEN
                json_extract(m.runtime_metadata,'$.receipt.kind')='delegation'
                AND EXISTS (SELECT 1 FROM json_each(:work) w
                    WHERE json_extract(w.value,'$[0]')=json_extract(m.runtime_metadata,'$.receipt.delegation_id')
                      AND json_extract(w.value,'$[1]')=json_extract(m.runtime_metadata,'$.receipt.work_id'))
              END
        )
        SELECT DISTINCT i.request_id,t.seq,CASE WHEN length(CAST(n.value AS BLOB))<=4096 THEN n.value END
        FROM tools a JOIN client_submissions i ON i.session_id=:session AND i.request_id=a.request
        JOIN messages t ON t.session_id=i.session_id AND t.terminal_request_id=i.request_id
        JOIN json_each(i.native_inputs) n ON CASE WHEN n.type='object'
             THEN json_extract(n.value,'$.attempt_id')=a.attempt AND json_extract(n.value,'$.thread_id')<>:native END
        WHERE a.seq<t.seq AND t.seq<(SELECT opening FROM handoff) AND t.type='result'
        LIMIT 1025
    """, {"session": session_id, "native": native_id, "work": json.dumps(sorted(work))}


def acp_resume_exits_query(session_id: str, native_id: str) -> tuple[str, dict[str, Any]]:
    return f"""
        WITH current_acp_exits AS MATERIALIZED (
            SELECT terminal_request_id
            FROM messages
            WHERE session_id=:session AND terminal_request_id IS NOT NULL
              AND CASE WHEN json_valid(tool_input) THEN
                  json_extract(tool_input,'$.acp_resume_exit.root_session_id')=:native END
        ), acp_steers AS MATERIALIZED ({acp_exit_steer_groups(current_history_only=True)}), candidates AS (
            SELECT {FACT_COLUMNS},opening.native_inputs AS opening_inputs,steers.inputs AS steer_inputs,
                coalesce(steers.member_count,0)<256 AND coalesce(steers.member_bytes,0)
                    + coalesce(length(CAST(opening.native_inputs AS BLOB)),0)<=262144
                AND coalesce(length(CAST(m.content AS BLOB)),0)+coalesce(length(CAST(m.runtime_metadata AS BLOB)),0)
                    + coalesce(length(CAST(m.tool_input AS BLOB)),0)<=262144 AS within_budget
            FROM current_acp_exits exits
            JOIN messages m ON m.session_id=:session AND m.terminal_request_id=exits.terminal_request_id
            {ACP_EXIT_JOIN_INPUTS}
        )
        SELECT within_budget,CASE WHEN within_budget THEN opening_inputs END,CASE WHEN within_budget THEN steer_inputs END,
            seq,role,type,CASE WHEN within_budget THEN content END,CASE WHEN within_budget THEN runtime_metadata END,
            CASE WHEN within_budget THEN tool_input END,terminal_request_id
        FROM candidates
    """, {"session": session_id, "native": native_id, "bounded": 1}


def acp_resume_inputs_query(
    session_id: str, native_id: str, transport: str, checked_exits: Iterable[str],
) -> tuple[str, dict[str, Any]]:
    return """
        WITH current_exits AS MATERIALIZED (SELECT value AS owner FROM json_each(:checked_exits)), candidates AS (
            SELECT n.value AS native_input,i.request_id,
                COALESCE(json_extract(i.payload,'$.operation.kind'),'message') AS operation,
                i.delivery_state,COALESCE(json_extract(i.payload,'$.source')='handoff'
                    OR i.reason_code='input_history_unconfirmed',0) AS installation,
                m.seq,m.role,m.type,m.content,m.runtime_metadata,m.tool_input,
                COALESCE(current_exits.owner,m.terminal_request_id) AS terminal_request_id,
                length(CAST(n.value AS BLOB))+coalesce(length(CAST(m.content AS BLOB)),0)
                    + coalesce(length(CAST(m.runtime_metadata AS BLOB)),0)
                    + coalesce(length(CAST(m.tool_input AS BLOB)),0)<=262144 AS within_budget
            FROM client_submissions AS i, json_each(i.native_inputs) AS n
            LEFT JOIN current_exits ON current_exits.owner=COALESCE(i.execution_owner,i.request_id)
            LEFT JOIN messages AS m ON current_exits.owner IS NULL AND m.session_id=i.session_id
                AND m.terminal_request_id=COALESCE(i.execution_owner,i.request_id)
            WHERE i.session_id=:session AND json_extract(n.value,'$.transport')=:transport
                AND json_extract(n.value,'$.thread_id')=:native
        )
        SELECT CASE WHEN within_budget THEN native_input END,request_id,operation,delivery_state,installation,
            seq,role,type,CASE WHEN within_budget THEN content END,
            CASE WHEN within_budget THEN runtime_metadata END,CASE WHEN within_budget THEN tool_input END,terminal_request_id
        FROM candidates
    """, {"session": session_id, "transport": transport, "native": native_id, "checked_exits": json.dumps(list(checked_exits))}


def acp_resume_audit_query(
    session_id: str, attempts: list[ResumeAuditScope],
) -> tuple[str, tuple[Any, ...]]:
    scopes = json.dumps(sorted({(item.request_id, item.attempt_id) for item in attempts}))
    windows = json.dumps([(item.request_id, item.attempt_id, item.terminal_seq, item.root, item.rpc, item.connection)
                          for item in attempts])
    return _ACP_RESUME_AUDIT, (windows, scopes, session_id, None, None, scopes)


class RuntimeHistory:
    """Index proved relations once per retained SQLite snapshot and session."""

    def __init__(self) -> None:
        self.facts: dict[int, RuntimeFact] = {}
        self._cards: dict[tuple[str, str, str], _WorkAnchors] = {}
        self._calls: dict[tuple[str, str, str], _CallAnchors] = {}
        self._generation_cards: dict[_CodexGeneration, set[str]] = {}

    def add(self, fact: RuntimeFact) -> None:
        if fact.seq in self.facts:
            raise RuntimeRecordError()
        self.facts[fact.seq] = fact
        record = fact.record
        work = record.work
        if work is not None:
            root = _work_root(root_key(record.source))
            key = fact.scope(work.card_id)
            card = self._cards.get(key)
            if card is None:
                card = self._cards[key] = _WorkAnchors(work, root)
            card.conflicting |= card.ref != work or card.root != root
            if fact.kind == "native_subagent":
                card.first_card = fact.seq if card.first_card is None else min(fact.seq, card.first_card)
            if work.kind == "command":
                command_source = replace(ToolSourceKey.from_record(record), card=work.parent_card_id)
                card.conflicting |= card.command_source is not None and card.command_source != command_source
                card.command_source = command_source
                if record.observation is None:
                    raise RuntimeRecordError()
                card.command_observations[fact.seq] = record.observation
            if (child := fact.work_subject) is not None:
                card.native_subjects.add(child[0])
                if not isinstance(record.source, CodexRecordSource) or len(child) == 2:
                    card.children.add(child)
                if isinstance(record.source, CodexRecordSource) and len(child) == 2:
                    source = record.source
                    generation = key[0], key[1], source.root_thread_id, source.root_turn_id, child[0], child[1]
                    card.codex_generations.add(generation)
                    self._generation_cards.setdefault(generation, set()).add(work.card_id)
            if (parent := fact.work_parent) is not None:
                card.native_parents.add(parent)
            if fact.codex_spawn is not None:
                card.codex_spawns.add(fact.codex_spawn)
        if (fact.is_call_anchor() or fact.kind == "tool_progress" or fact.command_delta is not None) and (
            call_id := fact.metadata.tool_call_id
        ) is not None:
            origin = ToolSourceKey.from_record(record)
            key = fact.scope(call_id)
            call = self._calls.get(key)
            if call is None:
                call = self._calls[key] = _CallAnchors(origin, fact.seq)
            call.conflicting |= call.source != origin
            call.first_seq = min(call.first_seq, fact.seq)
            if fact.command_delta is not None:
                call.command_deltas.append((fact.seq, fact.command_delta))
            if fact.kind == "tool_use" or fact.patch_mode == "snapshot":
                call.conflicting |= call.opening_seq is not None
                call.opening_seq = fact.seq
            if fact.kind == "tool_result":
                call.conflicting |= call.result_seq is not None
                call.result_seq = fact.seq

    def check(self, facts: Iterable[RuntimeFact]) -> None:
        self.check_command_queries(self.check_relations(facts))

    def acp_delegation_receipts(self, root: str, rpc: str, connection: str) -> set[tuple[str, str]]:
        """Only receipts from the selected attempt's original ACP input count."""
        receipts: set[tuple[str, str]] = set()
        for fact in self.facts.values():
            receipt = fact.metadata.receipt
            source = ToolSourceKey.from_record(fact.record)
            if (fact.kind == "tool_result" and receipt is not None and receipt.kind == "delegation"
                    and receipt.delegation_id and receipt.work_id and source.root == ("acp", root, rpc)
                    and source.connection_generation == connection):
                try:
                    self.check((fact,))
                except RuntimeRecordError:
                    continue
                receipts.add((receipt.delegation_id, receipt.work_id))
        return receipts

    def settled_acp_effects(
        self, root: str, rpc: str, connection: str, bg_starts: set[str], delegation_starts: set[tuple[str, str]],
    ) -> set[tuple[str, str]] | None:
        """Return proved delegation receipts once the original effects are settled."""
        def matches(source: ToolSourceKey) -> bool:
            return source.root == ("acp", root, rpc) and source.connection_generation == connection

        relevant: list[RuntimeFact] = []
        children: dict[str, RuntimeFact] = {}
        for fact in self.facts.values():
            record = fact.record
            source = record.source
            if matches(ToolSourceKey.from_record(record)):
                relevant.append(fact)
            if (fact.kind == "native_subagent" and isinstance(source, AcpRecordSource)
                    and source.root_session_id == root and source.input_group_id == rpc
                    and source.connection_generation in (None, connection)
                    and source.parent_session_id is not None and (work := record.work) is not None and work.kind is None):
                observation = record.observation
                if observation is None or observation.truncated or observation.coverage == "unavailable":
                    return None
                if work.card_id not in children or children[work.card_id].seq < fact.seq:
                    children[work.card_id] = fact
        for fact in children.values():
            observation = fact.record.observation
            if (observation is None or observation.observation_status != "closed"
                    or ACP_CHILD_STOP_STATUS.get(observation.stop_reason or "") != observation.status):
                return None
        proved_exits: set[tuple[str, str, str]] = set()
        self.check_command_queries(self.check_relations((*relevant, *children.values()), proved_exits=proved_exits))
        receipts = [receipt for fact in relevant if fact.kind == "tool_result" and (receipt := fact.metadata.receipt) is not None]
        delegations = {(receipt.delegation_id, receipt.work_id) for receipt in receipts
                       if receipt.kind == "delegation" and receipt.delegation_id and receipt.work_id}
        if (not bg_starts <= {receipt.task_id for receipt in receipts if receipt.kind == "bg"}
                or not delegation_starts <= delegations):
            return None
        linked: set[tuple[str, str, str]] = set()
        for key, card in self._cards.items():
            if card.command_source is None or not matches(card.command_source):
                continue
            if key not in proved_exits:
                return None
            request, attempt, _ = key
            if trigger := card.ref.trigger_tool_call_id:
                linked.add((request, attempt, trigger))
            linked.update((request, attempt, evidence.audit_tool_call_id) for evidence in card.command_observations.values()
                          if evidence.audit_tool_call_id is not None)

        for key, call in self._calls.items():
            if not matches(call.source):
                continue
            command = AcpCommandCall()
            for _, delta in sorted(call.command_deltas):
                command.apply(delta)
            if call.result_seq is None or (not command.settled and self.facts[call.result_seq].metadata.receipt is None):
                return None
            if command.launch_conflict or (key not in linked and command.may_have_launched
                                           and not command.proves_exit(command.observed_launch_id)):
                return None
        return delegations

    def check_relations(
        self, facts: Iterable[RuntimeFact], *, proved_exits: set[tuple[str, str, str]] | None = None,
    ) -> list[_CommandQuery]:
        """Check direct relations and return the ownership queries they require."""
        checked_cards: set[tuple[str, str, str]] = set()
        queries: list[_CommandQuery] = []
        for fact in facts:
            if (work := fact.record.work) is not None:
                key: tuple[str, str, str] | None = fact.scope(work.card_id)
                while key is not None and key not in checked_cards:
                    parent = self._check_work(key, queries, proved_exits=proved_exits)
                    checked_cards.add(key)
                    key = parent
            if fact.patch_mode is not None or fact.is_call_anchor() or fact.kind == "tool_progress":
                self._check_tool(fact)
            if fact.answer is not None:
                _check_answer_bodies(fact, (self.facts.get(seq) for seq in fact.answer.message_seqs))
        return queries

    def _check_work(
        self, key: tuple[str, str, str], queries: list[_CommandQuery],
        *, proved_exits: set[tuple[str, str, str]] | None,
    ) -> tuple[str, str, str] | None:
        card = self._cards.get(key)
        if card is None or not card.valid_card() or (first_seq := card.first_card) is None:
            raise RuntimeRecordError()
        if any(len(self._generation_cards[generation]) != 1 for generation in card.codex_generations):
            raise RuntimeRecordError()
        request, attempt, _ = key
        parent_id = card.ref.parent_card_id
        parent_key = (request, attempt, parent_id) if parent_id is not None else None
        parent = self._cards.get(parent_key) if parent_key is not None else None
        if parent_key is not None:
            if (parent is None or not parent.valid_card() or parent.first_card is None
                    or parent.first_card >= first_seq or parent.root != card.root):
                raise RuntimeRecordError()
            if card.native_parents and parent.native_subjects and card.native_parents != parent.native_subjects:
                raise RuntimeRecordError()
            if any((thread, turn) not in parent.children for thread, turn, _ in card.codex_spawns):
                raise RuntimeRecordError()
        if (trigger := card.ref.trigger_tool_call_id) is not None:
            call = self._calls.get((request, attempt, trigger))
            if (call is None or not call.valid() or call.first_seq >= first_seq
                    or _work_root(call.source.root) != card.root or call.source.card != parent_id):
                raise RuntimeRecordError()
            if card.codex_spawns and call.source.codex_item() not in card.codex_spawns:
                raise RuntimeRecordError()
            if parent is None:
                native_root = card.root[1] if card.root[0] in {"codex", "acp"} else None
                if call.source.child is not None or card.native_parents - {native_root}:
                    raise RuntimeRecordError()
            elif parent.children and call.source.child not in parent.children:
                raise RuntimeRecordError()
            if card.command_source is not None and card.command_source != call.source:
                raise RuntimeRecordError()
        if card.command_source is not None:
            exit_proven = self._check_command_audit(
                key, card, card.command_source, queries, check_exit=proved_exits is not None,
            )
            if proved_exits is not None and exit_proven:
                proved_exits.add(key)
        return parent_key

    def _check_command_audit(
        self, key: tuple[str, str, str], card: _WorkAnchors, source: ToolSourceKey, queries: list[_CommandQuery],
        *, check_exit: bool,
    ) -> bool:
        request, attempt, card_id = key
        linked: set[str] = set()
        timelines: dict[str, tuple[AcpCommandCall, deque[tuple[int, AcpCommandDelta]]]] = {}
        command_id: str | None = None
        exit_code: int | None = None
        description = ""
        closed_at: int | None = None
        order: AcpCommandOrder | None = None
        last_evidence: dict[str, int] = {}
        for seq, observation in sorted(card.command_observations.items()):
            if closed_at is not None:
                raise RuntimeRecordError()
            if observation.observation_status == "closed":
                if not linked or observation.audit_tool_call_id is not None:
                    raise RuntimeRecordError()
                closed_at = seq
            else:
                proof_seq = observation.audit_evidence_seq
                evidence = self.facts.get(proof_seq) if proof_seq is not None else None
                if (evidence is None or evidence.seq >= seq or evidence.scope(card_id) != key
                        or evidence.kind not in {"tool_patch", "tool_result"} or evidence.command_delta is None
                        or (audit_id := evidence.metadata.tool_call_id) is None
                        or evidence.seq <= last_evidence.get(audit_id, -1)):
                    raise RuntimeRecordError()
                last_evidence[audit_id] = evidence.seq
                call = self._calls.get((request, attempt, audit_id))
                if (call is None or not call.valid() or call.first_seq > evidence.seq
                        or call.source != source or ToolSourceKey.from_record(evidence.record) != call.source):
                    raise RuntimeRecordError()
                if audit_id not in timelines:
                    deltas = deque(sorted(call.command_deltas, key=lambda row: row[0]))
                    timelines[audit_id] = AcpCommandCall(), deltas
                state, deltas = timelines[audit_id]
                while deltas and deltas[0][0] <= evidence.seq:
                    state.apply(deltas.popleft()[1])
                already_linked = audit_id in linked
                native_id = state.identity(command_id if already_linked else None)
                if not native_id or (command_id is not None and native_id != command_id):
                    raise RuntimeRecordError()
                if not linked:
                    if (observation.audit_tool_call_id is not None or audit_id != card.ref.trigger_tool_call_id
                            or state.command_id != native_id):
                        raise RuntimeRecordError()
                    command_id = native_id
                    order = AcpCommandOrder(call.first_seq)
                elif observation.audit_tool_call_id != (None if already_linked else audit_id):
                    raise RuntimeRecordError()
                elif not already_linked and (order is None or not order.accepts(state.name, call.first_seq)):
                    raise RuntimeRecordError()
                assert order is not None
                if not already_linked or audit_id == card.ref.trigger_tool_call_id:
                    order = order.include(state.name, call.first_seq)
                if not already_linked and state.name == "command_status":
                    queries.append(_CommandQuery((request, attempt, source), call.first_seq, seq,
                                                 order.launch_opening, native_id))
                linked.add(audit_id)
                description = description or state.description
                if exit_code is None:
                    exit_code = state.disposition
            if observation.exit_code != exit_code or observation.presentation != {
                "name": ACP_COMMAND_CARD_NAME, "description": description,
            }:
                raise RuntimeRecordError()
        if not check_exit:
            return False
        # Association uses the referenced prefix. Settlement additionally
        # observes corrections made before the command recording closed.
        for state, deltas in timelines.values():
            while deltas and (closed_at is None or deltas[0][0] < closed_at):
                state.apply(deltas.popleft()[1])
            if state.proves_exit(command_id):
                return True
        return False

    def check_command_queries(self, queries: list[_CommandQuery]) -> None:
        if not queries:
            return
        by_origin: dict[tuple[str, str, ToolSourceKey], list[_CommandQuery]] = {}
        for query in queries:
            by_origin.setdefault(query.origin, []).append(query)
        deltas: dict[tuple[str, str, ToolSourceKey], list[tuple[int, int, AcpCommandDelta]]] = {}
        for (request, attempt, _), call in self._calls.items():
            origin = request, attempt, call.source
            if origin not in by_origin:
                continue
            if not call.valid():
                raise RuntimeRecordError()
            if any(delta.get("name") in ("run_command", ACP_UNNAMED_TOOL) for _, delta in call.command_deltas):
                deltas.setdefault(origin, []).extend((seq, call.first_seq, delta) for seq, delta in call.command_deltas)
        for origin, links in by_origin.items():
            pending = deque(sorted(deltas.get(origin, ())))
            launches: dict[int, AcpCommandCall] = {}
            # Resolve ownership against the prefix before the association,
            # which can be later than this query's own evidence.
            for query in sorted(links, key=lambda link: link.association_seq):
                while pending and pending[0][0] < query.association_seq:
                    _, opening, delta = pending.popleft()
                    launches.setdefault(opening, AcpCommandCall()).apply(delta)
                if query_has_competing_launch(launches.items(), query.command_id, query.opening, query.launch_opening):
                    raise RuntimeRecordError()

    def _check_tool(self, fact: RuntimeFact) -> None:
        identity = fact.metadata.tool_call_id
        assert identity is not None
        call = self._calls.get(fact.scope(identity))
        if call is None or not call.valid() or call.source != ToolSourceKey.from_record(fact.record):
            raise RuntimeRecordError()
        if fact.patch_mode == "update" and fact.seq <= call.first_seq:
            raise RuntimeRecordError()


def history_message(row: Mapping[str, Any]) -> MessageRead:
    return _MESSAGE_READER.validate_python(row)
