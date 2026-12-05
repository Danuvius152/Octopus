"""Rebuildable lookup keys over the original message rows."""

from __future__ import annotations

import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, closing
from functools import cache
from typing import TYPE_CHECKING, Any

from .harness.antigravity_output import ACP_UNNAMED_TOOL
from .sqlite_schema import statements

if TYPE_CHECKING:
    from .db.transaction import Transaction


def _indexable(raw: str) -> str:
    # SQL JSON accepts a TEXT NUL terminator and, on some SQLite versions,
    # interprets BLOBs as JSONB. Give it text after any encoding conversion.
    return (f"(typeof({raw}) IN ('text','blob') AND instr(CAST({raw} AS BLOB),X'00')=0 "
            f"AND json_valid(CAST({raw} AS TEXT)))")


def _json(raw: str) -> str:
    return f"CASE WHEN {_indexable(raw)} THEN CAST({raw} AS TEXT) END"


def _wide_blob(raw: str) -> str:
    prefix = f"hex(substr({raw},1,4))"
    return (f"(typeof({raw})='blob' AND (substr({prefix},1,4) IN ('FEFF','FFFE') "
            f"OR substr({prefix},1,2)='00' OR substr({prefix},3,2)='00'))")


_WIDE_CHUNK_UNITS = 64


def _wide_json_text(raw: str, *, patch_header: bool = False) -> str:
    """Transcode UTF-16/32 in blocks, including pairs split between blocks."""
    prefix = f"hex(substr({raw},1,4))"

    def code_point(word: str, digits: int) -> str:
        return "(" + " + ".join(f"(instr('0123456789ABCDEF',substr({word},-{i},1))-1)*{16**(i-1)}"
                                 for i in range(1, digits + 1)) + ")"

    # The patch projection compares only ASCII field names and values.
    # A validated non-ASCII code point cannot contribute to those matches.
    # '~' preserves both that distinction and JSON string syntax.
    scalar = "'~'" if patch_header else f"char({code_point('code', 8)})"
    pair = "'~'" if patch_header else (
        f"char(65536+({code_point('code', 4)}-55296)*1024+{code_point('following', 4)}-56320)"
    )

    # Fixed-width printable ASCII can be copied as a block. The GLOB anchors
    # every zero byte to a code unit, so removing pairs of zeros is lossless.
    def printable_ascii(width: int, little: bool) -> str:
        unit = "[2-7][0-9A-F]"
        zeros = "00" * (width - 1)
        pattern = (unit + zeros if little else zeros + unit) * _WIDE_CHUNK_UNITS
        return (f"WHEN width={width} AND little={int(little)} AND octets GLOB '{pattern}' "
                "THEN CAST(unhex(replace(octets,'00','')) AS TEXT)")

    ascii_blocks = "\n".join(printable_ascii(width, little) for width in (2, 4) for little in (False, True))
    return f"""CASE
      WHEN {_wide_blob(raw)} THEN (
        WITH RECURSIVE
        head AS (SELECT {prefix} AS pre),
        encoding(size,start,width,little) AS MATERIALIZED (
            SELECT length({raw}),
                CASE WHEN pre IN ('0000FEFF','FFFE0000') THEN 5
                     WHEN substr(pre,1,4) IN ('FEFF','FFFE') THEN 3 ELSE 1 END,
                CASE WHEN pre IN ('0000FEFF','FFFE0000') THEN 4
                     WHEN substr(pre,1,4) IN ('FEFF','FFFE') THEN 2
                     WHEN substr(pre,1,4)='0000' OR substr(pre,3,6)='000000' THEN 4 ELSE 2 END,
                substr(pre,1,4)='FFFE' OR (substr(pre,1,4) NOT IN ('FEFF','0000') AND substr(pre,3,2)='00')
            FROM head
        ),
        offsets(pos) AS (
            SELECT start FROM encoding WHERE (size-start+1)%width=0 AND size>=start
            UNION ALL
            SELECT pos+{_WIDE_CHUNK_UNITS}*width FROM offsets,encoding WHERE pos+{_WIDE_CHUNK_UNITS}*width<=size
        ),
        blocks AS MATERIALIZED (
            SELECT pos,width,little,hex(substr({raw},pos,{_WIDE_CHUNK_UNITS}*width)) AS octets,
                min({_WIDE_CHUNK_UNITS},(size-pos+1)/width) AS units,
                CASE WHEN pos=start THEN hex(zeroblob(width)) ELSE hex(substr({raw},pos-width,width)) END AS before,
                hex(substr({raw},pos+{_WIDE_CHUNK_UNITS}*width,width)) AS after
            FROM offsets CROSS JOIN encoding
        ),
        pieces AS (
          SELECT pos,CASE {ascii_blocks}
          ELSE (
            WITH RECURSIVE unit(i,word) AS (
                SELECT 0,b.before
                UNION ALL
                SELECT i+1,CASE WHEN i=b.units THEN b.after ELSE substr(b.octets,1+i*b.width*2,b.width*2) END
                FROM unit WHERE i<b.units OR (i=b.units AND b.after!='')
            ),
            nibbles AS (
                SELECT i,(CASE WHEN b.width=2 THEN '0000' ELSE '' END)||
                    CASE WHEN b.little THEN
                        substr(word,7,2)||substr(word,5,2)||substr(word,3,2)||substr(word,1,2)
                    ELSE word END AS code FROM unit
            ),
            neighbors AS (
                SELECT i,code,lag(code) OVER (ORDER BY i) AS previous,lead(code) OVER (ORDER BY i) AS following
                FROM nibbles
            ),
            characters AS (
                SELECT i,CASE
                    WHEN code BETWEEN '00000001' AND '0000007F' THEN CAST(unhex(substr(code,7,2)) AS TEXT)
                    WHEN b.width=2 AND code BETWEEN '0000D800' AND '0000DBFF'
                         AND following BETWEEN '0000DC00' AND '0000DFFF' THEN {pair}
                    WHEN b.width=2 AND code BETWEEN '0000DC00' AND '0000DFFF'
                         AND previous BETWEEN '0000D800' AND '0000DBFF' THEN ''
                    WHEN code BETWEEN '00000080' AND '0010FFFF'
                         AND code NOT BETWEEN '0000D800' AND '0000DFFF' THEN {scalar}
                END AS piece FROM neighbors WHERE i BETWEEN 1 AND b.units
            )
            SELECT CASE WHEN count(*)=count(piece) THEN group_concat(piece,'' ORDER BY i) END FROM characters
          ) END AS piece FROM blocks b
        )
        SELECT CASE WHEN count(*)=count(piece) THEN group_concat(piece,'' ORDER BY pos) END FROM pieces
      )
      WHEN typeof({raw})='blob' AND substr({prefix},1,6)='EFBBBF' THEN CAST(substr({raw},4) AS TEXT)
      ELSE {raw}
    END"""


def _utf8(raw: str) -> str:
    """Validate the exceptional non-ASCII bytes even on bare SQLite writers."""
    blob = f"CAST({raw} AS BLOB)"
    lead = f"hex(substr({blob},pos,1))"
    pair = f"hex(substr({blob},pos,2))"
    continuation = [f"hex(substr({blob},pos+{offset},1)) BETWEEN '80' AND 'BF'" for offset in (2, 3)]
    return f"""(CASE WHEN CAST({raw} AS TEXT) GLOB ('*[^' || char(9,10,13) || ' -~]*') THEN NOT EXISTS (
        WITH RECURSIVE utf8(pos) AS (
            SELECT 1 UNION ALL SELECT CASE
                WHEN {lead}<'80' THEN pos+1
                WHEN {pair} BETWEEN 'C280' AND 'DFBF'
                    AND hex(substr({blob},pos+1,1)) BETWEEN '80' AND 'BF' THEN pos+2
                WHEN ({pair} BETWEEN 'E0A0' AND 'E0BF' OR {pair} BETWEEN 'E180' AND 'ECBF'
                      OR {pair} BETWEEN 'ED80' AND 'ED9F' OR {pair} BETWEEN 'EE80' AND 'EFBF')
                    AND hex(substr({blob},pos+1,1)) BETWEEN '80' AND 'BF'
                    AND {continuation[0]} THEN pos+3
                WHEN ({pair} BETWEEN 'F090' AND 'F0BF' OR {pair} BETWEEN 'F180' AND 'F3BF'
                      OR {pair} BETWEEN 'F480' AND 'F48F')
                    AND hex(substr({blob},pos+1,1)) BETWEEN '80' AND 'BF'
                    AND {continuation[0]} AND {continuation[1]} THEN pos+4
                ELSE -1 END FROM utf8 WHERE pos BETWEEN 1 AND length({blob})
        ) SELECT 1 FROM utf8 WHERE pos=-1
    ) ELSE 1 END)"""


def _reliable(raw: str) -> str:
    return f"(CASE WHEN {_indexable(raw)} THEN {_utf8(raw)} ELSE 0 END)"


def _fields(
    column: str, objects: tuple[str, ...], keys: dict[str, str], *,
    where: str = "1", scope: bool = True,
) -> str:
    """Apply the same member walk to every occurrence, including escaped keys."""
    rows = []
    parent = _json(f"m.{column}")
    for pos, path in enumerate(objects):
        alias = f"object_{pos}"
        rows.append(f"CROSS JOIN json_each({parent}) {alias} ON {alias}.type='object' AND {alias}.key='{path}'")
        parent = f"CASE WHEN {alias}.type='object' THEN {alias}.value END"
    names = " ".join(f"WHEN '{key}' THEN '{relation}'" for key, relation in keys.items())
    allowed = ",".join(f"'{key}'" for key in keys)
    return f"""
        SELECT m.id AS message_id,m.session_id,m.seq AS seq,
            CASE field.key {names} END AS relation,field.atom AS value,
            {('m.request,m.attempt' if scope else "'',''")}
        FROM {'message_relation_headers' if scope else 'message_relation_rows'} m {' '.join(rows)}
        CROSS JOIN json_each({parent}) field
        WHERE {where} AND field.type='text' AND field.key IN ({allowed})
    """


def _single_member(parent: str, field: str) -> str:
    return f"""
        (SELECT CASE WHEN count(*)=1 AND min(member.type)='text' THEN min(member.atom) END
         FROM json_each({parent}) member WHERE member.key='{field}')
    """


def _optional_acp_segment(parent: str) -> str:
    return f"""(SELECT CASE WHEN count(*)=0 OR (count(*)=1 AND min(type)='null') THEN 'null'
             WHEN count(*)=1 AND min(type)='integer' AND typeof(min(atom))='integer' THEN json_quote(min(atom)) END
             FROM json_each({parent}) WHERE key='child_work_segment')"""


def _optional_acp_card(parent: str) -> str:
    card = _single_member("CASE WHEN min_work.type='object' THEN min_work.value END", "card_id")
    return f"""(SELECT CASE WHEN count(*)=0 OR (count(*)=1 AND min(type)='null') THEN 'null'
             WHEN count(*)=1 AND min(type)='object' AND {card} IS NOT NULL THEN json_quote({card}) END
             FROM json_each({parent}) min_work WHERE key='work')"""


_METADATA = _json("m.runtime_metadata")
_COMMAND_NAMES = f"('run_command','{ACP_UNNAMED_TOOL}')"
_REQUIRES_SCOPE = f"""(m.type='tool_patch' OR EXISTS (
    SELECT 1 FROM json_each({_METADATA}) f WHERE f.key='record'
))"""
_MISSING_SCOPE = " OR ".join(
    f"""NOT EXISTS (SELECT 1 FROM json_each({_METADATA}) f
                   WHERE f.key='{field}' AND f.type='text' AND f.atom!='')"""
    for field in ("request_id", "attempt_id")
)
CODEX_GENERATION_FIELDS = ("root_thread_id", "root_turn_id", "thread_id", "turn_id")
ACP_ORIGIN_FIELDS = ("root_session_id", "session_id", "input_group_id", "connection_generation")
_GENERATION = f"json_array({','.join(CODEX_GENERATION_FIELDS)})"
_SOURCE_FIELDS = ",".join(
    f"{_single_member('source.value', field)} AS {field}" for field in CODEX_GENERATION_FIELDS
)
_UNIQUE_GENERATION = " AND ".join(f"{field} IS NOT NULL AND {field}!=''" for field in CODEX_GENERATION_FIELDS)
_ORIGIN_FIELDS = ",".join(f"{_single_member('source.value', field)} AS acp_{field}" for field in ACP_ORIGIN_FIELDS)
_ORIGIN_COMPONENTS = ",".join(f"acp_{field}" for field in ACP_ORIGIN_FIELDS)
_COMPLETE_ORIGIN = " AND ".join(f"acp_{field} IS NOT NULL" for field in ACP_ORIGIN_FIELDS) + (
    " AND acp_card IS NOT NULL AND acp_segment IS NOT NULL"
)


_CLAIMS = " UNION ALL ".join((
    _fields("runtime_metadata", (), {"request_id": "request", "attempt_id": "attempt"}, scope=False),
    _fields("runtime_metadata", (), {"tool_call_id": "call"}),
    _fields("runtime_metadata", ("record", "work"), {
        "card_id": "card", "parent_card_id": "parent", "trigger_tool_call_id": "trigger",
    }),
    _fields("runtime_metadata", ("record", "observation"), {"audit_tool_call_id": "trigger"}),
))

_COLUMNS = "message_id,session_id,seq,relation,value,request,attempt"
_TABLE = "message_runtime_relations"
_STATE = "message_relation_integrity"
_SOURCE = "message_relation_claims"
# The command window lookup narrows the same raw claims to calls with a
# possible command name, indexed by when both the event and name exist.
_COMMAND_EVENTS = "message_relation_command_events"
_EVENT_COLUMNS = "message_id,session_id,request,attempt,call,kind,origin,seq,available_seq"


def _command_events(calls: str) -> str:
    """An event can have command evidence once its first possible name exists."""
    return f"""
        WITH qualified AS MATERIALIZED (
            SELECT c.*,(
                SELECT n.seq FROM {_TABLE} n WHERE n.session_id=c.session_id AND n.relation='command_call'
                    AND n.value=c.value AND n.request=c.request AND n.attempt=c.attempt
                ORDER BY n.seq LIMIT 1
            ) first_name FROM ({calls}) c WHERE c.request!='' AND c.attempt!=''
        )
        SELECT DISTINCT o.message_id,o.session_id,c.request,c.attempt,c.value,o.relation,o.value,o.seq,max(o.seq,c.first_name)
        FROM qualified c CROSS JOIN {_TABLE} o ON o.message_id=c.message_id
            AND o.relation IN ('acp_origin','acp_ambiguous_origin')
        WHERE c.first_name IS NOT NULL
    """

MESSAGE_RELATION_SCHEMA = f"""
CREATE TABLE {_TABLE} (
    message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    relation TEXT NOT NULL,
    value TEXT NOT NULL,
    request TEXT NOT NULL,
    attempt TEXT NOT NULL,
    PRIMARY KEY (session_id,relation,value,request,attempt,seq,message_id)
) WITHOUT ROWID;
CREATE INDEX message_runtime_relations_row ON {_TABLE}(message_id,relation,value);
CREATE INDEX message_runtime_relations_sequence ON {_TABLE}(session_id,seq,message_id);
CREATE INDEX message_runtime_relations_unindexable ON {_TABLE}(session_id,seq,message_id,value)
    WHERE relation='unindexable';
CREATE TABLE {_COMMAND_EVENTS} (
    message_id INTEGER NOT NULL,
    session_id TEXT NOT NULL,
    request TEXT NOT NULL,
    attempt TEXT NOT NULL,
    call TEXT NOT NULL,
    kind TEXT NOT NULL,
    origin TEXT NOT NULL,
    seq INTEGER NOT NULL,
    available_seq INTEGER NOT NULL,
    PRIMARY KEY (session_id,kind,origin,request,attempt,available_seq,message_id,call)
) WITHOUT ROWID;
CREATE INDEX message_relation_command_events_row ON {_COMMAND_EVENTS}(message_id);
CREATE INDEX message_relation_command_events_call ON {_COMMAND_EVENTS}(session_id,request,attempt,call);
CREATE TABLE {_STATE} (
    id INTEGER PRIMARY KEY CHECK (id=1),
    writing INTEGER NOT NULL CHECK (writing BETWEEN 0 AND 2),
    dirty INTEGER NOT NULL CHECK (dirty IN (0,1)),
    working_id INTEGER CHECK (working_id IS NULL OR writing>0)
);
INSERT INTO {_STATE}(id,writing,dirty) VALUES (1,0,0);
"""

def _select_claims(originals: str) -> str:
    return f"""
WITH originals AS NOT MATERIALIZED ({originals}), message_relation_rows AS MATERIALIZED (
    SELECT id,session_id,seq,type,terminal_request_id,tool_name,
        runtime_metadata IS NOT NULL AS has_metadata, {_wide_json_text('runtime_metadata')} AS runtime_metadata,
        coalesce(length(CAST(runtime_metadata AS BLOB)),0) AS metadata_bytes,
        tool_input IS NOT NULL AS has_inputs,
        CASE WHEN type='native_subagent' THEN {_wide_json_text('tool_input')} END AS tool_input,
        CASE WHEN type='native_subagent' THEN coalesce(length(CAST(tool_input AS BLOB)),0) ELSE 0 END AS input_bytes,
        type='tool_patch' AND {_wide_blob('content')} AS wide_patch,
        CASE WHEN type='tool_patch' THEN {_wide_json_text('content', patch_header=True)} END AS content
    FROM originals
), message_relation_headers AS (
    SELECT m.*, CASE WHEN raw_attempt!='' THEN raw_request ELSE '' END AS request,
                CASE WHEN raw_request!='' THEN raw_attempt ELSE '' END AS attempt
    FROM (SELECT m.*, coalesce({_single_member(_METADATA, 'request_id')},'') AS raw_request,
                      coalesce({_single_member(_METADATA, 'attempt_id')},'') AS raw_attempt FROM message_relation_rows m) m
), message_relation_codex_sources AS (
    SELECT m.id AS message_id,m.session_id,m.seq,m.request,m.attempt,source.value AS source,
           {_SOURCE_FIELDS}
    FROM message_relation_headers m
    CROSS JOIN json_each({_METADATA}) record ON record.key='record' AND record.type='object'
    CROSS JOIN json_each(CASE WHEN record.type='object' THEN record.value END) source
      ON source.key='source' AND source.type='object'
    WHERE EXISTS (SELECT 1 FROM json_each(CASE WHEN source.type='object' THEN source.value END) f
                  WHERE f.key='kind' AND f.atom='codex')
      AND NOT (m.type='native_subagent'
               AND EXISTS (SELECT 1 FROM json_each(source.value) i WHERE i.key='item_id')
               AND NOT EXISTS (SELECT 1 FROM json_each(source.value) i WHERE i.key='item_id'
                               AND (i.type!='text' OR i.atom='')))
      AND EXISTS (SELECT 1 FROM json_each({_METADATA}) r
                  CROSS JOIN json_each(CASE WHEN r.type='object' THEN r.value END) w
                  WHERE r.key='record' AND w.key='work' AND w.type='object')
), message_relation_acp_sources AS (
    SELECT m.id AS message_id,m.session_id,m.seq,m.request,m.attempt,source.value AS source,
        {_ORIGIN_FIELDS},{_optional_acp_segment('source.value')} AS acp_segment,
        {_optional_acp_card('record.value')} AS acp_card
    FROM message_relation_headers m
    CROSS JOIN json_each({_METADATA}) record ON record.key='record' AND record.type='object'
    CROSS JOIN json_each(CASE WHEN record.type='object' THEN record.value END) source
        ON source.key='source' AND source.type='object'
    WHERE m.type IN ('tool_use','tool_patch','tool_result','tool_progress')
      AND EXISTS (SELECT 1 FROM json_each(CASE WHEN source.type='object' THEN source.value END) f
                  WHERE f.key='kind' AND f.atom='acp')
), message_relation_legacy_sources AS (
    SELECT m.id AS message_id,m.session_id,m.seq,m.request,m.attempt,m.type,source.value AS source,
        {_SOURCE_FIELDS}, CASE WHEN m.type='native_subagent' THEN {_json('m.tool_input')} END AS inputs
    FROM message_relation_headers m
    CROSS JOIN json_each({_METADATA}) source ON source.key='native' AND source.type='object'
), message_relation_patch_headers AS MATERIALIZED (
    SELECT m.id,m.session_id,m.seq,m.request,m.attempt,
        CASE WHEN m.wide_patch THEN {_indexable('m.content')} ELSE {_reliable('m.content')} END AS reliable,
        {_single_member(_json('m.content'), 'mode')}='update' AS is_update,
        (SELECT json_group_array(DISTINCT name.atom) FROM json_each({_json('m.content')}) name
         WHERE name.key='name' AND name.type='text' AND name.atom IN {_COMMAND_NAMES}) AS names
    FROM message_relation_headers m WHERE m.type='tool_patch'
), message_relation_row_claims({_COLUMNS}) AS MATERIALIZED (
    {_CLAIMS}
    UNION ALL
    SELECT message_id,session_id,seq,'codex_generation',{_GENERATION},request,attempt
    FROM message_relation_codex_sources
    WHERE {_UNIQUE_GENERATION} AND thread_id!=root_thread_id
    UNION ALL
    SELECT m.message_id,m.session_id,m.seq,'codex_ambiguous_turn',turn.atom,m.request,m.attempt
    FROM message_relation_codex_sources m CROSS JOIN json_each(m.source) turn
    WHERE NOT ({_UNIQUE_GENERATION}) AND turn.key='turn_id' AND turn.type='text' AND turn.atom!=''
    UNION ALL
    SELECT message_id,session_id,seq,'acp_origin',json_array({_ORIGIN_COMPONENTS},json(acp_card),json(acp_segment)),request,attempt
    FROM message_relation_acp_sources WHERE {_COMPLETE_ORIGIN}
    UNION ALL
    SELECT m.message_id,m.session_id,m.seq,'acp_ambiguous_origin',scope.atom,m.request,m.attempt
    FROM message_relation_acp_sources m CROSS JOIN json_each(m.source) scope
    WHERE NOT ({_COMPLETE_ORIGIN}) AND scope.key='input_group_id' AND scope.type='text'
    UNION ALL
    SELECT message_id,session_id,seq,'legacy_output',{_GENERATION},request,attempt
    FROM message_relation_legacy_sources WHERE type!='native_subagent' AND {_UNIQUE_GENERATION}
    UNION ALL
    SELECT m.message_id,m.session_id,m.seq,'legacy_ambiguous_turn',turn.atom,m.request,m.attempt
    FROM message_relation_legacy_sources m CROSS JOIN json_each(m.source) turn
    WHERE m.type!='native_subagent' AND NOT ({_UNIQUE_GENERATION}) AND turn.key='turn_id' AND turn.type='text'
    UNION ALL
    SELECT m.message_id,m.session_id,m.seq,
        CASE WHEN root_thread_id IS NULL OR root_turn_id IS NULL THEN 'legacy_ambiguous_card' ELSE 'legacy_card' END,
        CASE WHEN root_thread_id IS NULL OR root_turn_id IS NULL THEN card.atom
             ELSE json_array(root_thread_id,root_turn_id,card.atom) END,m.request,m.attempt
    FROM message_relation_legacy_sources m CROSS JOIN json_each(m.inputs) card
    WHERE m.type='native_subagent' AND card.key='card_id' AND card.type='text'
    UNION ALL
    SELECT m.message_id,m.session_id,m.seq,'legacy_observation',json_array(root_thread_id,root_turn_id,
        {_single_member('m.inputs', 'native_thread_id')},{_single_member('m.inputs', 'native_turn_id')}),m.request,m.attempt
    FROM message_relation_legacy_sources m
    WHERE m.type='native_subagent' AND root_thread_id IS NOT NULL AND root_turn_id IS NOT NULL
        AND {_single_member('m.inputs', 'native_thread_id')} IS NOT NULL
        AND {_single_member('m.inputs', 'native_turn_id')} IS NOT NULL
    UNION ALL
    SELECT m.message_id,m.session_id,m.seq,'legacy_ambiguous_observation',turn.atom,m.request,m.attempt
    FROM message_relation_legacy_sources m CROSS JOIN json_each(m.inputs) turn
    WHERE m.type='native_subagent' AND turn.key='native_turn_id' AND turn.type='text'
        AND (root_thread_id IS NULL OR root_turn_id IS NULL OR {_single_member('m.inputs', 'native_thread_id')} IS NULL
        OR {_single_member('m.inputs', 'native_turn_id')} IS NULL)
    UNION ALL
    SELECT m.id,m.session_id,m.seq,'unindexable',CAST(m.metadata_bytes+m.input_bytes AS TEXT),'',''
    FROM message_relation_rows m
    WHERE (m.has_metadata AND NOT {_reliable('m.runtime_metadata')})
        OR json_type({_METADATA}) NOT IN ('object','null')
        OR ({_REQUIRES_SCOPE} AND ({_MISSING_SCOPE}))
        OR (m.type='native_subagent' AND m.has_inputs AND NOT {_reliable('m.tool_input')})
    UNION ALL
    SELECT m.id,m.session_id,m.seq,'command_name',m.tool_name,m.request,m.attempt FROM message_relation_headers m
    WHERE m.type IN ('tool_use','tool_patch','tool_result','tool_progress') AND m.tool_name IN {_COMMAND_NAMES}
    UNION ALL
    SELECT p.id,p.session_id,p.seq,'command_name',name.atom,p.request,p.attempt
    FROM message_relation_patch_headers p CROSS JOIN json_each(p.names) name
    UNION ALL
    SELECT id,session_id,seq,'command_name','unindexable',request,attempt FROM message_relation_patch_headers
    WHERE NOT reliable
    UNION ALL
    SELECT id,session_id,seq,'patch_mode','update','','' FROM message_relation_patch_headers
    WHERE reliable AND is_update
    UNION ALL
    SELECT m.id,m.session_id,m.seq,'kind',m.type,'','' FROM message_relation_rows m
    WHERE m.type IN ('tool_use','tool_patch','tool_result','tool_progress','native_subagent','result')
    UNION ALL
    SELECT m.id,m.session_id,m.seq,'terminal',m.terminal_request_id,'','' FROM message_relation_rows m
    WHERE m.terminal_request_id IS NOT NULL
)
SELECT {_COLUMNS} FROM message_relation_row_claims
UNION ALL
SELECT c.message_id,c.session_id,c.seq,
       CASE WHEN c.request='' THEN 'ambiguous_command_call' ELSE 'command_call' END,
       CASE WHEN c.request='' THEN '' ELSE c.value END,c.request,c.attempt
FROM message_relation_row_claims c
WHERE c.relation='call' AND c.message_id IN (
    SELECT n.message_id FROM message_relation_row_claims n WHERE n.relation='command_name'
)
"""

_STORED_ORIGINALS = f"""
    SELECT m.* FROM {_STATE} state CROSS JOIN messages m ON m.id=state.working_id WHERE state.id=1
    UNION ALL
    SELECT m.* FROM {_STATE} state CROSS JOIN messages m WHERE state.id=1 AND state.working_id IS NULL
"""
MESSAGE_RELATION_SCHEMA += f"CREATE VIEW {_SOURCE}({_COLUMNS}) AS {_select_claims(_STORED_ORIGINALS)};\n"


def _refresh_command_call(event: str, row: str, *, sequence_check: str) -> str:
    same_call = (f"session_id={row}.session_id AND request={row}.request AND attempt={row}.attempt "
                 f"AND value={row}.value")
    events = _command_events(f"SELECT {_COLUMNS} FROM {_TABLE} WHERE {same_call} AND relation='call'")
    return f"""
        CREATE TRIGGER message_relation_command_call_{event.lower()} AFTER {event} ON {_TABLE}
        WHEN {row}.relation='command_call'
         AND (SELECT writing=0 OR working_id IS NOT NULL FROM {_STATE} WHERE id=1)
         AND NOT EXISTS (SELECT 1 FROM {_TABLE} WHERE {same_call} AND relation='command_call' AND {sequence_check})
        BEGIN
            UPDATE {_STATE} SET writing=writing+1 WHERE id=1;
            DELETE FROM {_COMMAND_EVENTS} WHERE session_id={row}.session_id AND request={row}.request
                AND attempt={row}.attempt AND call={row}.value;
            INSERT INTO {_COMMAND_EVENTS} ({_EVENT_COLUMNS}) SELECT * FROM ({events});
            UPDATE {_STATE} SET writing=writing-1 WHERE id=1;
        END;
    """


def _maintain(event: str, *, remove: bool, add: bool) -> str:
    deletion = f"DELETE FROM {_TABLE} WHERE message_id=OLD.id" if remove else ""
    if deletion:
        deletion += " AND OLD.id IS NOT NEW.id;" if add else ";"
    # REPLACE can delete a conflicting message without firing its delete
    # trigger on a bare connection. Collect displaced rows by the three keys
    # constrained on messages. A surviving row never loses its relations.
    event_rows = _command_events(f"SELECT {_COLUMNS} FROM {_TABLE} WHERE message_id=NEW.id AND relation='call'")
    insertion = f"""
        DELETE FROM {_TABLE} WHERE message_id=NEW.id;
        DELETE FROM {_TABLE} WHERE session_id=NEW.session_id AND seq=NEW.seq
            AND NOT EXISTS (SELECT 1 FROM messages WHERE id={_TABLE}.message_id);
        DELETE FROM {_TABLE} WHERE message_id IN (
            SELECT message_id FROM {_TABLE} r WHERE session_id=NEW.session_id
            AND relation='terminal' AND value=NEW.terminal_request_id
            AND NOT EXISTS (SELECT 1 FROM messages WHERE id=r.message_id)
        );
        INSERT INTO {_TABLE} SELECT DISTINCT {_COLUMNS} FROM {_SOURCE};
        DELETE FROM {_COMMAND_EVENTS} WHERE message_id=NEW.id;
        INSERT INTO {_COMMAND_EVENTS} ({_EVENT_COLUMNS}) SELECT * FROM ({event_rows});
    """ if add else ""
    # SQLite UPDATE OF id misses updates through the implicit rowid aliases.
    tracked = ("id", "session_id", "seq", "type", "runtime_metadata", "tool_input", "tool_name", "content",
               "terminal_request_id")
    if event == "insert":
        # A transcript writer installs the new session's claims before commit.
        condition = f"WHEN (SELECT writing=1 AND working_id IS NULL FROM {_STATE} WHERE id=1) IS NOT 1"
    elif event == "update":
        condition = "WHEN " + " OR ".join(f"OLD.{field} IS NOT NEW.{field}" for field in tracked)
    else:
        condition = ""
    # The cascade can delete rows before the message's AFTER DELETE trigger.
    # Run first, including on connections that have foreign keys disabled.
    when = "BEFORE" if event == "delete" else "AFTER"
    return f"""
    CREATE TRIGGER message_relation_message_{event} {when} {event.upper()} ON messages {condition} BEGIN
        UPDATE {_STATE} SET writing=1,working_id={'NEW' if add else 'OLD'}.id WHERE id=1;
        {deletion}
        {insertion}
        UPDATE {_STATE} SET writing=0,working_id=NULL WHERE id=1;
    END;
    """


MESSAGE_RELATION_SCHEMA += (
    _maintain("insert", remove=False, add=True)
    + _maintain("update", remove=True, add=True)
    + _maintain("delete", remove=True, add=False)
    + _refresh_command_call("INSERT", "NEW", sequence_check="(seq,message_id)<(NEW.seq,NEW.message_id)")
    + _refresh_command_call("DELETE", "OLD", sequence_check="seq<=OLD.seq")
)
MESSAGE_RELATION_SCHEMA += f"""
    CREATE TRIGGER message_relation_command_event_delete AFTER DELETE ON {_TABLE}
    WHEN OLD.relation='call'
        AND (SELECT writing=0 OR working_id IS NOT NULL FROM {_STATE} WHERE id=1)
    BEGIN
        UPDATE {_STATE} SET writing=writing+1 WHERE id=1;
        DELETE FROM {_COMMAND_EVENTS} WHERE message_id=OLD.message_id;
        UPDATE {_STATE} SET writing=writing-1 WHERE id=1;
    END;
"""
for _event in ("INSERT", "UPDATE", "DELETE"):
    # An implicit replacement can cascade after its original row disappears.
    _guard = "AND EXISTS (SELECT 1 FROM messages WHERE id=OLD.message_id)" if _event == "DELETE" else ""
    MESSAGE_RELATION_SCHEMA += f"""
    CREATE TRIGGER message_relation_guard_{_event.lower()} AFTER {_event} ON {_TABLE}
    WHEN (SELECT writing FROM {_STATE} WHERE id=1)=0 {_guard}
    BEGIN UPDATE {_STATE} SET dirty=1 WHERE id=1; END;
    CREATE TRIGGER message_relation_command_guard_{_event.lower()} AFTER {_event} ON {_COMMAND_EVENTS}
    WHEN (SELECT writing FROM {_STATE} WHERE id=1)=0
    BEGIN UPDATE {_STATE} SET dirty=1 WHERE id=1; END;
    """


_RELATION_CATALOG = """
    SELECT json_group_object(name,sql) FROM (
        SELECT name,sql FROM sqlite_schema
        WHERE name GLOB 'message_runtime_relations*' OR name GLOB 'message_relation_*'
        ORDER BY name
    )
"""


@cache
def _expected_relation_catalog() -> str:
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.execute("CREATE TABLE messages(id INTEGER PRIMARY KEY)")
        for statement in statements(MESSAGE_RELATION_SCHEMA):
            reference.execute(statement)
        return reference.execute(_RELATION_CATALOG).fetchone()[0]


def retained_relation_metadata_probe(table: str) -> tuple[str, tuple[str]] | None:
    """The exact initialized row is metadata belonging to the empty layout."""
    if table != _STATE:
        return None
    return (
        f"""SELECT 1 FROM {_STATE}
            WHERE ({_RELATION_CATALOG}) IS NOT ?
                OR id IS NOT 1 OR writing IS NOT 0 OR dirty IS NOT 0 OR working_id IS NOT NULL
            LIMIT 1""",
        (_expected_relation_catalog(),),
    )


async def require_message_relations(tx: Transaction) -> None:
    from .runtime_record_reads import MessageRelationsUnconfirmed

    catalog = await tx.fetch_one(_RELATION_CATALOG)
    if (catalog != (_expected_relation_catalog(),)
            or await tx.fetch_one(f"SELECT writing,dirty,working_id FROM {_STATE} WHERE id=1") != (0, 0, None)):
        raise MessageRelationsUnconfirmed()


type ForkMessageClaim = tuple[int, str, bytes, bytes, bytes]
_FORK_CLAIM_COLUMNS = "seq,relation,CAST(value AS BLOB),CAST(request AS BLOB),CAST(attempt AS BLOB)"
_REWRITTEN_FORK_ORIGINAL = _select_claims("""
    SELECT 0 AS id,'' AS session_id,? AS seq,? AS type,? AS terminal_request_id,
           ? AS tool_name,? AS runtime_metadata,? AS tool_input,? AS content
""")
_IMPORTED_SESSION_CLAIMS = _select_claims("SELECT * FROM messages WHERE session_id=?")


async def snapshot_fork_relations(
    tx: Transaction, parent_id: str, after_seq: int, rewritten: dict[int, tuple[Any, ...]],
) -> tuple[ForkMessageClaim, ...]:
    """Capture lookups while the originals and their projection share a snapshot."""
    await require_message_relations(tx)
    original = await tx.fetch_all(
        f"SELECT {_FORK_CLAIM_COLUMNS} FROM {_TABLE} WHERE session_id=? AND seq<=?", (parent_id, after_seq),
    )
    claims = [row for row in original if row[0] not in rewritten]
    for values in rewritten.values():
        claims.extend(await tx.fetch_all(f"SELECT DISTINCT {_FORK_CLAIM_COLUMNS} FROM ({_REWRITTEN_FORK_ORIGINAL})", values))
    return tuple(claims)


@asynccontextmanager
async def install_new_session_relations(
    tx: Transaction, session_id: str, *, fork_claims: tuple[ForkMessageClaim, ...] | None = None,
) -> AsyncIterator[None]:
    """Project the new session's bulk insert inside the caller's write transaction."""
    await require_message_relations(tx)
    if fork_claims is not None:
        last_message_id, = await tx.fetch_one("SELECT coalesce(max(id),0) FROM messages")
    await tx.execute(f"UPDATE {_STATE} SET writing=1 WHERE id=1")
    yield
    if fork_claims is None:
        await tx.execute(f"INSERT INTO {_TABLE} SELECT DISTINCT {_COLUMNS} FROM ({_IMPORTED_SESSION_CLAIMS})", (session_id,))
    else:
        # The copied rows have newly allocated IDs and unique sequences. Use
        # the new ID range even when the original sequence index is missing.
        message_ids: dict[int, int] = dict(await tx.fetch_all(
            "SELECT seq,id FROM messages WHERE id>? AND session_id=?", (last_message_id, session_id),
        ))
        await tx.execute_many(
            f"""INSERT INTO {_TABLE} ({_COLUMNS}) VALUES (
                ?,?,?,?,CAST(? AS TEXT),CAST(? AS TEXT),CAST(? AS TEXT)
            )""",
            ((message_ids[seq], session_id, seq, relation, value, request, attempt)
             for seq, relation, value, request, attempt in fork_claims),
        )
    events = _command_events(f"SELECT {_COLUMNS} FROM {_TABLE} WHERE session_id=? AND relation='call'")
    await tx.execute(f"INSERT INTO {_COMMAND_EVENTS} ({_EVENT_COLUMNS}) {events}", (session_id,))
    await tx.execute(f"UPDATE {_STATE} SET writing=0 WHERE id=1")


def _matches_originals(db: sqlite3.Connection) -> bool:
    def matches(stored: str, rebuilt: str) -> bool:
        return all(db.execute(f"SELECT 1 FROM ({left} EXCEPT {right}) LIMIT 1").fetchone() is None
                   for left, right in ((stored, rebuilt), (rebuilt, stored)))

    command_events = _command_events(f"SELECT {_COLUMNS} FROM {_TABLE} WHERE relation='call'")
    return (matches(f"SELECT {_COLUMNS} FROM {_TABLE}", f"SELECT {_COLUMNS} FROM {_SOURCE}")
            and matches(f"SELECT {_EVENT_COLUMNS} FROM {_COMMAND_EVENTS}", f"SELECT * FROM ({command_events})"))


def verify_message_relations(db: sqlite3.Connection) -> None:
    state = db.execute(f"SELECT writing,dirty,working_id FROM {_STATE} WHERE id=1").fetchone()
    if state is None or tuple(state) != (0, 0, None) or not _matches_originals(db):
        raise RuntimeError("Primary database message runtime relations are inconsistent")


def scoped_relation_join(
    relation: str, value: str, scope: str = "p", matches: str = "r", *, bounds: str = "1",
    ambiguous_only: bool = False,
) -> str:
    """Look up ordinary keys exactly and retain keys with ambiguous scope for checking."""
    lanes = "" if ambiguous_only else "CROSS JOIN (SELECT 0 AS broad UNION ALL SELECT 1) lanes"
    request = "''" if ambiguous_only else f"CASE lanes.broad WHEN 0 THEN {scope}.request ELSE '' END"
    attempt = "''" if ambiguous_only else f"CASE lanes.broad WHEN 0 THEN {scope}.attempt ELSE '' END"
    ordinary = "" if ambiguous_only else "lanes.broad=0 OR"
    return f"""
        {lanes}
        CROSS JOIN {_TABLE} {matches}
        ON {matches}.session_id=:session AND {matches}.relation='{relation}'
        AND {matches}.value={value}
        AND {matches}.request={request} AND {matches}.attempt={attempt}
        AND ({bounds})
        AND (:through_id IS NULL OR {matches}.message_id<=:through_id)
        AND ({ordinary} (
            EXISTS (SELECT 1 FROM {_TABLE} f WHERE f.message_id={matches}.message_id
                    AND f.relation='request' AND f.value={scope}.request)
            AND EXISTS (SELECT 1 FROM {_TABLE} f WHERE f.message_id={matches}.message_id
                        AND f.relation='attempt' AND f.value={scope}.attempt)
        ))
    """


UNINDEXABLE_MESSAGES = """
    SELECT message_id,CAST(value AS INTEGER) FROM message_runtime_relations INDEXED BY message_runtime_relations_unindexable
    WHERE session_id=:session AND relation='unindexable'
    AND (:through_id IS NULL OR message_id<=:through_id)
"""


RELATION_FALLBACK_BYTES = 1024 * 1024
_RELATION_FALLBACK_ROWS = 1024


def unindexed_candidate_ctes(rows: str = UNINDEXABLE_MESSAGES) -> str:
    """Check the projected byte counts without loading the original payloads."""
    return f"""
        unindexed_ids(id,bytes) AS MATERIALIZED ({rows} LIMIT {_RELATION_FALLBACK_ROWS + 1}),
        unindexed_budget(available) AS MATERIALIZED (
            SELECT count(*)<={_RELATION_FALLBACK_ROWS} AND coalesce(sum(bytes),0)<={RELATION_FALLBACK_BYTES}
            FROM unindexed_ids
        ),
        unindexed_candidates(id) AS (
            SELECT id FROM unindexed_budget CROSS JOIN unindexed_ids WHERE available
        )
    """


def rebuild_message_relations(db: sqlite3.Connection) -> None:
    """Rebuild inside the caller's offline writer transaction."""
    if not db.in_transaction:
        raise RuntimeError("Message relation rebuild requires a transaction")
    if db.execute(_RELATION_CATALOG).fetchone()[0] != _expected_relation_catalog():
        raise RuntimeError("Primary database message relation definitions are inconsistent")
    db.execute(f"UPDATE {_STATE} SET writing=1,working_id=NULL WHERE id=1")
    db.execute(f"DELETE FROM {_COMMAND_EVENTS}")
    db.execute(f"DELETE FROM {_TABLE}")
    db.execute(f"INSERT INTO {_TABLE} SELECT DISTINCT {_COLUMNS} FROM {_SOURCE}")
    db.execute(f"INSERT INTO {_COMMAND_EVENTS} " + _command_events(f"SELECT {_COLUMNS} FROM {_TABLE} WHERE relation='call'"))
    if not _matches_originals(db):
        raise RuntimeError("Primary database message runtime relations could not be rebuilt")
    db.execute(f"UPDATE {_STATE} SET writing=0,dirty=0 WHERE id=1")
    verify_message_relations(db)


def projection_space_estimate(db: sqlite3.Connection) -> int:
    """Estimate bytes for the relation tables, indexes, construction and WAL."""
    claims = _select_claims("SELECT * FROM main.messages")
    key_bytes = " + ".join(f"length(CAST({key} AS BLOB))" for key in (
        "session_id", "relation", "value", "request", "attempt",
    ))
    relations, events = db.execute(f"""
        WITH claims({_COLUMNS}) AS MATERIALIZED ({claims}),
        weighted AS (
            SELECT message_id,relation,request,attempt,64 + {key_bytes} AS bytes
            FROM (SELECT DISTINCT {_COLUMNS} FROM claims)
        ), sized_messages AS (
            SELECT sum(bytes) AS relation_bytes,
                count(*) FILTER (WHERE relation='call' AND request!='' AND attempt!='') AS calls,
                coalesce(sum(bytes) FILTER (WHERE relation='call' AND request!='' AND attempt!=''),0) AS call_bytes,
                count(*) FILTER (WHERE relation IN ('acp_origin','acp_ambiguous_origin')) AS origins,
                coalesce(sum(bytes) FILTER (WHERE relation IN ('acp_origin','acp_ambiguous_origin')),0) AS origin_bytes
            FROM weighted GROUP BY message_id
        )
        SELECT coalesce(sum(relation_bytes),0),coalesce(sum(call_bytes*origins+origin_bytes*calls),0)
        FROM sized_messages
    """).fetchone()
    # Secondary indexes on WITHOUT ROWID tables can repeat the primary key.
    # Allow for every declared index, partially filled pages and transient
    # construction writes in addition to the retained pages.
    return 3 * (4 * int(relations) + 3 * int(events))
