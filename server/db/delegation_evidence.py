"""Keep delegation admission with the original caller's retained input."""

from __future__ import annotations

import json
import sqlite3
from bisect import bisect_left
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from ..knowledge import RequestRef
from .forks import published_session
from .transaction import OptionalReadBudgetExceeded, Transaction

_FIELD = "delegation_admissions"
_MAX_ADMISSIONS = 4096
_MAX_BYTES = 256 * 1024

# json_each preserves every declaration, including repeated object keys.
# The evidence body contains only IDs and an attribution flag.
_SAVED = """
    SELECT i.session_id,i.request_id,i.rowid,s.backend,d.type,d.value
    FROM client_submissions i JOIN sessions s ON s.id=i.session_id
    JOIN json_each(CASE WHEN json_valid(i.payload) THEN i.payload END) d
      ON d.key='delegation_admissions'
"""

_ACCEPTED_CHILD_INPUT = """
    CASE WHEN json_valid(i.receipt) AND json_valid(i.payload) THEN
        json_type(i.receipt,'$.accepted')='true'
        AND json_extract(i.payload,'$.source')='delegation'
        AND json_extract(i.payload,'$.delivery_id') IS NULL
        AND json_type(i.payload,'$.work_id')='text' AND json_extract(i.payload,'$.work_id')<>''
    END
"""

_HUMAN_SNAPSHOT_AGREES = """
    CASE WHEN json_valid(child.delegation_state) AND json_valid(i.payload) THEN
        CASE WHEN json_extract(child.delegation_state,'$.work_id')=json_extract(i.payload,'$.work_id')
             THEN (SELECT count(*)=1 AND min(field.type='true') FROM json_each(child.delegation_state) field
                   WHERE field.key='human_caller')
             ELSE 1 END
        ELSE 1 END
"""

# Match any declaration of this work before checking uniqueness. A competing
# work ID must not hide the selected round. The projection uses integer zero
# for ambiguous identity, NULL for absent evidence and text for saved JSON.
_ROUND_CONTEXT = """
    (SELECT CASE WHEN count(*) FILTER (WHERE f.key='work_id')>1
                     OR count(*) FILTER (WHERE f.key='knowledge_context')>1 THEN 0
                 ELSE max(f.value) FILTER (WHERE f.key='knowledge_context' AND f.type='text') END
     FROM json_each(CASE WHEN json_valid(child.delegation_state) THEN child.delegation_state END) f
     WHERE f.key IN ('work_id','knowledge_context')
     HAVING count(*) FILTER (WHERE f.key='work_id' AND f.type='text'
                             AND f.value=json_extract(i.payload,'$.work_id'))>0)
"""

_LIVE = f"""
    WITH admitted AS MATERIALIZED (
        SELECT child.id,i.rowid AS ordinal,json_extract(i.payload,'$.work_id') AS work,
               (SELECT CASE WHEN count(*)=0 THEN 0
                            WHEN count(*)=1 AND max(h.type)='true' AND {_HUMAN_SNAPSHOT_AGREES} THEN 1 ELSE -1 END
                FROM json_each(i.payload) h WHERE h.key='delegation_human') AS human,
               CASE WHEN json_type(i.payload,'$.delegation_caller_conflict') IS NOT NULL THEN 0
                    ELSE {_ROUND_CONTEXT} END AS context
        FROM (SELECT id,parent_session_id,user_id,origin,
                     coalesce(:superseded_snapshot,delegation_state) AS delegation_state FROM sessions) child
        JOIN client_submissions i ON i.session_id=child.id
        WHERE child.parent_session_id=:parent AND child.origin='delegation' AND child.user_id IS :user
          AND (:child IS NULL OR child.id=:child)
          AND i.rowid>:after AND {_ACCEPTED_CHILD_INPUT}
          AND (:work IS NULL OR json_extract(i.payload,'$.work_id')=:work)
          AND (:superseded_snapshot IS NULL OR json_extract(i.payload,'$.work_id') IN (
              SELECT value FROM json_each(CASE WHEN json_valid(:superseded_snapshot) THEN :superseded_snapshot END)
              WHERE key='work_id' AND type='text'
          ))
        LIMIT :limit
    )
    SELECT id,ordinal,work,human,
        CASE WHEN context=0 THEN 0 WHEN json_valid(context) THEN
            CASE WHEN EXISTS (SELECT 1 FROM json_each(context) f WHERE f.key IN ('version','value')
                              GROUP BY f.key HAVING count(*)>1)
                OR (SELECT count(*) FROM json_each(context,'$.value') f WHERE f.key='return_binding')>1
                OR (SELECT count(*) FROM json_each(context,'$.value.return_binding') f WHERE f.key='reference')>1
                OR EXISTS (SELECT 1 FROM json_each(context,'$.value.return_binding.reference') f
                           WHERE f.key IN ('session_id','user_id','request_id') GROUP BY f.key HAVING count(*)>1)
            THEN 0 WHEN json_type(context,'$.version')='integer' AND json_extract(context,'$.version')=1
                         AND json_type(context,'$.value.return_binding.reference')='object'
                         AND length(CAST(json_extract(context,'$.value.return_binding.reference') AS BLOB))<=4096
            THEN json_extract(context,'$.value.return_binding.reference') END END
    FROM admitted
"""

type DelegationAdmission = tuple[str, str]


class DelegationAdmissionConflict(ValueError):
    """Retained child input and its caller evidence cannot be reconciled."""


@dataclass(frozen=True)
class SavedDelegationAdmission:
    request: str
    rowid: int
    direct: bool


@dataclass(frozen=True)
class LiveDelegationAdmission:
    pair: DelegationAdmission
    rowid: int
    caller: str | None
    human: bool

    def check_claim(self, claim: SavedDelegationAdmission) -> None:
        if (self.human or not claim.direct or claim.rowid >= self.rowid
                or (self.caller is not None and self.caller != claim.request)):
            raise DelegationAdmissionConflict("Delegation admission conflicts with the original child input")


def _live_admission(row: tuple, parent: str, user_id: str | None) -> LiveDelegationAdmission:
    child, ordinal, work, human, raw = row
    if human not in (0, 1):
        raise DelegationAdmissionConflict("Invalid human delegation origin")
    if raw == 0:
        raise DelegationAdmissionConflict("Unresolved delegation caller evidence")
    reference = json.loads(raw) if raw is not None else {}
    request = reference.get("request_id")
    caller = request if (isinstance(request, str) and request
                         and set(reference) == {"session_id", "user_id", "request_id"}
                         and (reference["session_id"], reference["user_id"]) == (parent, user_id)) else None
    return LiveDelegationAdmission((child, work), ordinal, caller, human == 1)


def _decode_admissions(rows: Iterable[tuple]) -> dict[tuple[str, DelegationAdmission], SavedDelegationAdmission]:
    admitted: dict[tuple[str, DelegationAdmission], SavedDelegationAdmission] = {}
    claims: set[tuple[str, str]] = set()
    for parent, request, rowid, backend, kind, value in rows:
        if ((parent, request) in claims or backend != "antigravity-cli" or kind != "array"
                or not isinstance(value, str)):
            raise ValueError("Invalid declaration of delegation admissions")
        claims.add((parent, request))
        items = json.loads(value)
        for item in items:
            if (not isinstance(item, list) or len(item) != 3
                    or not all(isinstance(identity, str) and identity for identity in item[:2])
                    or type(item[2]) is not bool):
                raise ValueError("Invalid delegation admission")
            delegation_id, work_id, direct = item
            key = parent, (delegation_id, work_id)
            if key in admitted:
                raise ValueError("Delegation admission has multiple owners")
            admitted[key] = SavedDelegationAdmission(request, rowid, direct)
    return admitted


def verify_delegation_admissions(db: sqlite3.Connection) -> None:
    if db.execute(f"""
        SELECT 1 FROM sessions child JOIN client_submissions i ON i.session_id=child.id
        JOIN json_each(CASE WHEN json_valid(i.payload) THEN i.payload END) h
            ON h.key IN ('delegation_human','delegation_caller_conflict')
        GROUP BY i.rowid,h.key
        HAVING count(*)<>1 OR max(h.type)<>'true' OR child.origin IS NOT 'delegation'
            OR NOT COALESCE(({_ACCEPTED_CHILD_INPUT}),0)
            OR (h.key='delegation_human' AND NOT ({_HUMAN_SNAPSHOT_AGREES}))
        LIMIT 1
    """).fetchone() is not None:
        raise ValueError("Invalid delegation caller marker")
    entries = _decode_admissions(db.execute(_SAVED))
    parents: dict[DelegationAdmission, str] = {}
    for (parent, pair), entry in entries.items():
        child_id, work_id = pair
        if parents.setdefault(pair, parent) != parent or parent == child_id:
            raise ValueError("Delegation admission belongs to a different parent")
        relationship = db.execute(
            "SELECT p.user_id FROM sessions c JOIN sessions p ON p.id=? WHERE c.id=?", (parent, child_id),
        ).fetchone()
        # A deleted child leaves only the parent's durable admission.
        if relationship is not None:
            owner, = relationship
            rows = db.execute(_LIVE, {"parent": parent, "user": owner, "after": 0, "child": child_id,
                                      "work": work_id, "limit": 2, "superseded_snapshot": None}).fetchall()
            if len(rows) != 1:
                raise ValueError("Delegation admission conflicts with its child relationship")
            _live_admission(rows[0], parent, owner).check_claim(entry)


async def _saved_for_parent(
    tx: Transaction, parent: str, work: set[DelegationAdmission], *,
    requests: Collection[str] = (), first: int | None = None, bounded: bool = True,
) -> dict[DelegationAdmission, SavedDelegationAdmission]:
    # Read current names, unknown deletion anchors in range, and other
    # declarations only when they claim one of the same work identities.
    cursor = await tx.execute("""
        WITH declarations AS MATERIALIZED (
            SELECT i.request_id,i.rowid,s.backend,d.type,d.value
            FROM client_submissions i JOIN sessions s ON s.id=i.session_id
            JOIN json_each(CASE WHEN json_valid(i.payload) THEN i.payload END) d ON d.key='delegation_admissions'
            WHERE i.session_id=:parent
        ), entries AS MATERIALIZED (
            SELECT d.rowid, json_extract(e.value,'$[0]') AS child, json_extract(e.value,'$[1]') AS work,
                json_type(e.value,'$[2]') AS attribution
            FROM declarations d JOIN json_each(CASE WHEN d.type='array' THEN d.value END) e ON e.type='array'
        ), selected AS MATERIALIZED (
            SELECT rowid FROM declarations WHERE request_id IN (SELECT value FROM json_each(:requests))
            UNION SELECT rowid FROM declarations WHERE rowid>=:first AND type<>'array'
            UNION SELECT rowid FROM entries WHERE rowid>=:first AND attribution='false'
        ), identities AS MATERIALIZED (
            SELECT child,work FROM entries WHERE rowid IN (SELECT rowid FROM selected)
            UNION SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(:work)
        ), relevant AS (
            SELECT rowid FROM selected
            UNION SELECT e.rowid FROM entries e JOIN identities i USING (child,work)
        )
        SELECT :parent,d.request_id,d.rowid,d.backend,d.type,
            CASE WHEN NOT :bounded OR length(CAST(d.value AS BLOB))<=262144 THEN d.value END
        FROM declarations d JOIN relevant r USING (rowid)
        LIMIT :limit
    """, {"parent": parent, "requests": json.dumps(sorted(requests)), "first": first,
          "bounded": bounded, "limit": _MAX_ADMISSIONS + 1 if bounded else -1,
          "work": json.dumps(sorted(work))})
    try:
        rows: list[tuple] = []
        remaining = _MAX_BYTES
        while batch := await cursor.fetchmany(64):
            for row in batch:
                value = row[-1]
                if value is None:
                    raise ValueError("Delegation admission is missing or oversized")
                if bounded:
                    remaining -= len(str(value).encode("utf-8"))
                    if remaining < 0 or len(rows) >= _MAX_ADMISSIONS:
                        raise OptionalReadBudgetExceeded()
                rows.append(row)
        return {effect: entry for (_, effect), entry in _decode_admissions(rows).items()}
    finally:
        await cursor.close()


async def _live_for_parent(
    tx: Transaction, parent: str, user_id: str | None, after: int, *, child_id: str | None = None,
) -> list[LiveDelegationAdmission]:
    # Cold resume is optional and bounded. Deletion must retain the accepted
    # identities, so it reads the exact child's compact projection.
    bounded = child_id is None
    rows = await tx.execute(_LIVE, {"parent": parent, "user": user_id, "after": after, "child": child_id,
                                   "work": None, "limit": _MAX_ADMISSIONS + 1 if bounded else -1,
                                   "superseded_snapshot": None})
    try:
        remaining = _MAX_BYTES
        result: list[LiveDelegationAdmission] = []
        while batch := await rows.fetchmany(64):
            for row in batch:
                if bounded:
                    remaining -= sum(len(value.encode("utf-8")) for value in row if isinstance(value, str))
                    if remaining < 0 or len(result) >= _MAX_ADMISSIONS:
                        raise OptionalReadBudgetExceeded()
                result.append(_live_admission(row, parent, user_id))
        return result
    finally:
        await rows.close()


async def _append(tx: Transaction, parent: str, request: str, admissions: dict[DelegationAdmission, bool]) -> None:
    # Writes originate in SQLite's serialized child admission or deletion.
    # Rewrite only this server-owned member, keeping the admitted input intact.
    saved = _decode_admissions(await tx.fetch_all(
        _SAVED + " WHERE i.session_id=? AND i.request_id=?", (parent, request),
    ))
    encoded = [[*pair, fact.direct] for (_, pair), fact in saved.items()]
    encoded.extend([*pair, direct] for pair, direct in admissions.items() if (parent, pair) not in saved)
    await tx.execute(
        "UPDATE client_submissions SET payload=json_set(payload,?,json(?)) WHERE session_id=? AND request_id=?",
        (f"$.{_FIELD}", json.dumps(encoded, separators=(",", ":")), parent, request),
    )


async def record_delegation_admission(
    tx: Transaction, caller: RequestRef, child_id: str, work_id: str,
) -> None:
    owner = await tx.fetch_one(
        "SELECT 1 FROM client_submissions i JOIN sessions s ON s.id=i.session_id "
        "WHERE i.session_id=? AND i.request_id=? AND s.user_id IS ? AND s.backend='antigravity-cli'",
        (caller.session_id, caller.request_id, caller.user_id),
    )
    if owner is not None:
        await _append(tx, caller.session_id, caller.request_id, {(child_id, work_id): True})


async def preserve_superseded_delegation_conflicts(
    tx: Transaction, parent: str, user_id: str | None, child: str, snapshot: str,
) -> None:
    # The CAS and this write share a transaction. Keep the unresolved fact
    # with the original accepted input when its round snapshot is replaced.
    if await tx.fetch_one("SELECT 1 FROM sessions WHERE id=? AND backend='antigravity-cli'", (parent,)) is None:
        return
    rows = await tx.fetch_all(_LIVE, {
        "parent": parent, "user": user_id, "after": 0, "child": child, "work": None,
        "limit": -1, "superseded_snapshot": snapshot,
    })
    conflicts: list[int] = []
    live: list[LiveDelegationAdmission] = []
    for row in rows:
        try:
            live.append(_live_admission(row, parent, user_id))
        except DelegationAdmissionConflict:
            conflicts.append(row[1])
    if live:
        try:
            saved = await _saved_for_parent(tx, parent, {item.pair for item in live}, bounded=False)
        except (ValueError, RecursionError):
            # Contradictory declarations remain on the parent after replacement.
            saved = {}
        for item in live:
            claim = saved.get(item.pair)
            if claim is not None:
                try:
                    item.check_claim(claim)
                except DelegationAdmissionConflict:
                    conflicts.append(item.rowid)
    if conflicts:
        await tx.execute(
            "UPDATE client_submissions SET payload=json_set(payload,'$.delegation_caller_conflict',json('true')) "
            "WHERE rowid IN (SELECT value FROM json_each(?))", (json.dumps(conflicts),),
        )


async def read_delegation_admissions(
    tx: Transaction, parent: str, requests: set[str],
) -> tuple[dict[str, set[DelegationAdmission]], set[DelegationAdmission]]:
    selected = dict(await tx.fetch_all(
        "SELECT request_id,rowid FROM client_submissions WHERE session_id=? AND request_id IN (SELECT value FROM json_each(?))",
        (parent, json.dumps(sorted(requests))),
    ))
    if not selected:
        return {}, set()
    begin = min(selected.values())
    owner, = await tx.fetch_one("SELECT user_id FROM sessions WHERE id=?", (parent,))
    live = await _live_for_parent(tx, parent, owner, begin)
    saved = await _saved_for_parent(tx, parent, {item.pair for item in live}, requests=requests, first=begin)
    starts: dict[str, set[DelegationAdmission]] = {}
    unknown: set[DelegationAdmission] = set()
    for pair, fact in saved.items():
        if fact.direct and fact.request in selected:
            starts.setdefault(fact.request, set()).add(pair)
        elif not fact.direct and fact.rowid >= begin:
            unknown.add(pair)
    for item in live:
        if item.pair in saved:
            item.check_claim(saved[item.pair])
            continue
        if item.human:
            continue
        if item.caller is None:
            unknown.add(item.pair)
        elif item.caller in selected:
            if selected[item.caller] >= item.rowid:
                raise ValueError("Delegation caller was submitted after its child")
            starts.setdefault(item.caller, set()).add(item.pair)
    return starts, unknown


async def _deletion_admissions(tx: Transaction, child: str) -> tuple[str, list[LiveDelegationAdmission]] | None:
    relation = await tx.fetch_one(
        "SELECT parent.id,parent.user_id FROM sessions child JOIN sessions parent ON parent.id=child.parent_session_id "
        f"WHERE child.id=? AND child.origin='delegation' AND {published_session('child')} "
        f"AND {published_session('parent')} "
        "AND child.user_id IS parent.user_id AND parent.backend='antigravity-cli'", (child,),
    )
    if relation is None:
        return None
    parent, owner = relation
    remaining: list[LiveDelegationAdmission] = []
    try:
        children = await _live_for_parent(tx, parent, owner, 0, child_id=child)
        if not children:
            return None
        saved = await _saved_for_parent(tx, parent, {item.pair for item in children}, bounded=False)
        for item in children:
            if item.pair in saved:
                item.check_claim(saved[item.pair])
            elif not item.human:
                remaining.append(item)
    except DelegationAdmissionConflict:
        raise
    except (ValueError, RecursionError) as error:
        raise DelegationAdmissionConflict("Cannot reconcile delegation admissions before deletion") from error
    return parent, remaining


async def check_delegation_deletion(tx: Transaction, child: str) -> None:
    await _deletion_admissions(tx, child)


async def preserve_deleted_delegation_admissions(tx: Transaction, child: str) -> None:
    admissions = await _deletion_admissions(tx, child)
    if admissions is None:
        return
    parent, remaining = admissions
    if not remaining:
        return
    anchors = await tx.fetch_all(
        "SELECT rowid,request_id FROM client_submissions WHERE session_id=? AND payload IS NOT NULL ORDER BY rowid",
        (parent,),
    )
    ordinals = [ordinal for ordinal, _ in anchors]
    positions = {request: ordinal for ordinal, request in anchors}
    by_request: dict[str, dict[DelegationAdmission, bool]] = {}
    for item in remaining:
        if item.caller is not None:
            position = positions.get(item.caller)
            if position is None:
                # Old human entries kept their own synthetic request ID.
                continue
            if position < item.rowid:
                by_request.setdefault(item.caller, {})[item.pair] = True
                continue
        # An unknown caller retains only the order bound. The last older
        # parent submission survives both deletion and full backup.
        index = bisect_left(ordinals, item.rowid) - 1
        if index >= 0:
            by_request.setdefault(anchors[index][1], {})[item.pair] = False
    for request, entries in by_request.items():
        await _append(tx, parent, request, entries)
