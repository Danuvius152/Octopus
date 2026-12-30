"""Resolve product references within one owned, read-only transcript snapshot.

There is no native history client here. Optional uncollected history and
unbound spawn observations are unavailable; malformed saved records fail the
query rather than pretending that necessary output was never collected.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from pydantic import ValidationError

from ..message_relations import (
    require_message_relations,
    scoped_relation_join,
    unindexed_candidate_ctes,
)
from ..models import (
    LegacyMessageContent,
    MessageContent,
    NativeDetailPage,
    NativeSource,
    RuntimeMetadata,
    SubagentRun,
)
from ..runtime_record_reads import (
    UNINDEXED_SCOPED_RELATIONS,
    RuntimeRecordError,
    RuntimeRecordReadBudgetExceeded,
    SavedToolContext,
    _object_claims,
    history_message,
)
from ..runtime_records import CodexRecordSource, child_key
from .forks import published_session
from .projection import RecordProjection
from .sessions import (
    _MESSAGE_COLUMNS,
    _read_history_rows,
    has_duplicate_message_sequences,
)
from .transaction import Transaction

_MESSAGE = RecordProjection(
    "seq", "role", "type", "content", "tool_name", "tool_input", "tool_use_id",
    "runtime_metadata", "is_error", ("session_id", "session_id_ref"), "cost", "attachments", "created_at",
)
_WORK_OUTPUT = "'text','thinking','tool_use','tool_result','tool_patch','native_compaction'"


class NativeDetailError(ValueError):
    pass


def _message(row: Any) -> MessageContent:
    values = _MESSAGE.read(row)
    for key in ("content", "tool_input", "runtime_metadata", "attachments"):
        values[key] = json.loads(values[key]) if values[key] is not None else ([] if key == "attachments" else None)
    return MessageContent.model_validate(values)


def _legacy_claims(raw: bytes | None) -> dict[str, list[Any]]:
    try:
        fields = json.loads(raw, object_pairs_hook=_object_claims) if raw is not None else {}
    except (ValueError, TypeError, RecursionError):
        raise NativeDetailError("invalid_native_identity") from None
    if fields is None:
        return {}
    if not isinstance(fields, dict):
        raise NativeDetailError("invalid_native_identity")
    return fields


def _require_unique_claims(claims: dict[str, list[Any]], fields: Iterable[str]) -> None:
    if any(len(claims.get(field, ())) > 1 for field in fields):
        raise NativeDetailError("conflicting_native_identity")


def _legacy_matches(
    claims: dict[str, list[Any]], identity: RuntimeMetadata, **native_scope: str,
) -> bool:
    if (identity.request_id not in claims.get("request_id", ())
            or identity.attempt_id not in claims.get("attempt_id", ())):
        return False
    assert identity.native is not None
    target = {"root_thread_id": identity.native.root_thread_id, "root_turn_id": identity.native.root_turn_id,
              **native_scope}
    for native in claims.get("native", ()):
        if isinstance(native, dict) and all(value in native.get(key, ()) for key, value in target.items()):
            _require_unique_claims(claims, RuntimeMetadata.model_fields)
            _require_unique_claims(native, NativeSource.model_fields)
            if "record" in claims:
                raise NativeDetailError("conflicting_native_identity")
            try:
                NativeSource.model_validate({key: values[0] for key, values in native.items()})
            except ValidationError:
                raise NativeDetailError("invalid_native_identity") from None
            return True
    return False


async def _legacy_members(
    tx: Transaction, session_id: str, identity: RuntimeMetadata, *,
    card_scope: dict[str, str] | None = None, **native_scope: str,
) -> list[int]:
    source = identity.native
    assert source is not None
    params: dict[str, Any] = {
        "session": session_id, "request": identity.request_id, "attempt": identity.attempt_id,
        "root": source.root_thread_id, "root_turn": source.root_turn_id,
        "through_id": None, "observations": card_scope is not None,
    }
    if card_scope is not None and "card_id" in card_scope:
        params["card"] = card_scope["card_id"]
        claimed = f"""
            SELECT r.message_id FROM p {scoped_relation_join('legacy_card', 'json_array(:root,:root_turn,:card)')}
            UNION SELECT r.message_id FROM p {scoped_relation_join('legacy_ambiguous_card', ':card')}
        """
    else:
        if card_scope is None:
            relation, ambiguous = "legacy_output", "legacy_ambiguous_turn"
            params.update(thread=native_scope["thread_id"], turn=native_scope["turn_id"])
        else:
            relation, ambiguous = "legacy_observation", "legacy_ambiguous_observation"
            params.update(thread=card_scope["native_thread_id"], turn=card_scope["native_turn_id"])
        claimed = f"""
            SELECT r.message_id FROM p {scoped_relation_join(relation, 'json_array(:root,:root_turn,:thread,:turn)')}
            UNION SELECT r.message_id FROM p {scoped_relation_join(ambiguous, ':turn')}
        """
    sql = f"""
        WITH p(request,attempt) AS (VALUES (:request,:attempt)),
        {unindexed_candidate_ctes()},
        candidates(id) AS MATERIALIZED (
            {claimed} UNION SELECT id FROM unindexed_candidates
        )
        SELECT m.seq,CAST(m.runtime_metadata AS BLOB),
            CASE WHEN :observations THEN CAST(m.tool_input AS BLOB) END
        FROM unindexed_budget budget CROSS JOIN candidates c CROSS JOIN messages m ON m.id=c.id
        WHERE budget.available AND (m.type='native_subagent')=:observations
        UNION ALL SELECT NULL,NULL,NULL FROM unindexed_budget WHERE NOT available ORDER BY 1
    """
    rows = await tx.fetch_all(sql, params)
    members = []
    for seq, raw, inputs in rows:
        if seq is None:
            raise RuntimeRecordReadBudgetExceeded()
        if not _legacy_matches(_legacy_claims(raw), identity, **native_scope):
            continue
        if card_scope is not None:
            card = _legacy_claims(inputs)
            if not all(expected in card.get(field, ()) for field, expected in card_scope.items()):
                continue
            _require_unique_claims(card, ("card_id", "task_id", "native_thread_id", "native_turn_id",
                                          "parent_thread_id", "tool_call_id"))
        members.append(seq)
    return members


async def _legacy_messages(tx: Transaction, session_id: str, sequences: list[int]) -> list[MessageContent]:
    rows = await tx.fetch_all(
        f"SELECT {_MESSAGE} FROM messages WHERE session_id=? AND seq IN (SELECT value FROM json_each(?)) ORDER BY seq",
        (session_id, json.dumps(sequences)),
    )
    return [_message(row) for row in rows]


async def read_native_details(
    tx: Transaction, session_id: str, user_id: str | None, anchor_seq: int,
    *, after_seq: int | None, limit: int, tool_context: SavedToolContext | None = None,
    audit_through_seq: int | None = None,
) -> NativeDetailPage:
    if await tx.fetch_one(
        f"SELECT id FROM sessions WHERE id=? AND user_id IS ? AND {published_session()}", (session_id, user_id),
    ) is None:
        raise NativeDetailError("not_found")
    if await has_duplicate_message_sequences(tx, session_id):
        raise NativeDetailError("duplicate_message_sequences")
    await require_message_relations(tx)
    row = await tx.fetch_one(f"SELECT {_MESSAGE} FROM messages WHERE session_id=? AND seq=?", (session_id, anchor_seq))
    if row is None:
        raise NativeDetailError("not_found")
    anchor = _message(row)
    identity = anchor.runtime_metadata
    if identity is not None and identity.record is not None:
        return await _read_versioned_details(tx, session_id, anchor, after_seq=after_seq, limit=limit,
                                             tool_context=tool_context, audit_through_seq=audit_through_seq)
    if audit_through_seq is not None:
        raise NativeDetailError("invalid_detail_cursor")
    if identity is None or identity.native is None:
        raise NativeDetailError("not_found")
    source = identity.native
    if not all((identity.request_id, identity.attempt_id, source.root_thread_id, source.root_turn_id)):
        raise NativeDetailError("invalid_native_identity")
    card = anchor.tool_input or {}
    if anchor.type == "native_subagent":
        thread = card.get("native_thread_id")
        card_id = card.get("card_id")
        if not isinstance(thread, str) or not thread or not isinstance(card_id, str) or not card_id:
            raise NativeDetailError("not_found")
        observation_seqs = await _legacy_members(tx, session_id, identity, card_scope={"card_id": card_id})
    else:
        if anchor.type not in {"text", "thinking", "tool_use", "tool_result"}:
            raise NativeDetailError("not_found")
        thread = source.thread_id
        if not thread or not source.turn_id:
            raise NativeDetailError("invalid_native_identity")
        observation_seqs = await _legacy_members(tx, session_id, identity,
            card_scope={"native_thread_id": thread, "native_turn_id": source.turn_id})
    if thread == source.root_thread_id:
        raise NativeDetailError("not_found")
    child_data: dict[str, Any] = dict(task_id=thread, native_thread_id=thread, status="unknown", runtime_metadata=identity)
    turns = set()
    if anchor.type != "native_subagent":
        turns.add(source.turn_id)
    for observation in await _legacy_messages(tx, session_id, observation_seqs):
        patch = observation.tool_input or {}
        if patch.get("native_thread_id") != thread:
            raise NativeDetailError("conflicting_native_identity")
        if patch.get("native_turn_id"):
            native = observation.runtime_metadata.native if observation.runtime_metadata else None
            if native is None or (native.thread_id, native.turn_id) != (thread, patch["native_turn_id"]):
                raise NativeDetailError("conflicting_native_identity")
            turns.add(patch["native_turn_id"])
            if "stop_reason" in patch:
                child_data["stop_reason"] = patch["stop_reason"]
        child_data.update({key: value for key, value in patch.items() if value is not None and value != ""})
        child_data["runtime_metadata"] = observation.runtime_metadata
        child_data["status_seq"] = observation.seq
    if len(turns) > 1:
        raise NativeDetailError("conflicting_native_identity")
    child = SubagentRun.model_validate(child_data)
    turn = next(iter(turns), None)
    if not turn:
        if after_seq is not None:
            raise NativeDetailError("invalid_detail_cursor")
        return NativeDetailPage(anchor_seq=anchor_seq, child=child, availability="not_collected")
    child.native_turn_id = turn
    members = await _legacy_members(tx, session_id, identity, thread_id=thread, turn_id=turn)
    if after_seq is not None and after_seq not in members:
        raise NativeDetailError("invalid_detail_cursor")
    page = [seq for seq in members if after_seq is None or after_seq < seq][:limit + 1]
    messages = [LegacyMessageContent.model_validate(message.model_dump())
                for message in await _legacy_messages(tx, session_id, page[:limit])]
    return NativeDetailPage(anchor_seq=anchor_seq, child=child, availability="available" if members else "not_collected",
        messages=messages, next_after_seq=messages[-1].seq if messages else None, has_more=len(page) > limit)


async def _read_versioned_details(
    tx: Transaction, session_id: str, anchor: MessageContent, *,
    after_seq: int | None, limit: int, tool_context: SavedToolContext | None, audit_through_seq: int | None,
) -> NativeDetailPage:
    identity = anchor.runtime_metadata
    assert identity is not None and identity.record is not None and anchor.seq is not None
    association = identity.record.work
    if association is None or anchor.type not in {
        "native_subagent", "text", "thinking", "tool_use", "tool_result", "tool_patch", "native_compaction",
    }:
        raise NativeDetailError("not_found")
    params = {"session": session_id, "request": identity.request_id, "attempt": identity.attempt_id,
              "card": association.card_id, "anchor": anchor.seq, "through_id": None}
    # The exceptional row may be a real member even if SQL could not read
    # its keys. Select it before deciding availability and cursor membership.
    unindexed = await tx.fetch_all(UNINDEXED_SCOPED_RELATIONS, {
        **params, "scopes": json.dumps([[identity.request_id, identity.attempt_id]]),
    })
    unindexed_members: list[int] = []
    unindexed_calls: list[tuple[int, str]] = []
    unindexed_triggers: list[tuple[int, str]] = []
    for row_id, kind, raw, _, _ in unindexed:
        if row_id is None:
            if kind is None:
                raise RuntimeRecordReadBudgetExceeded()
            raise RuntimeRecordError()
        claims = json.loads(raw)
        if association.card_id in claims["cards"]:
            unindexed_members.append(row_id)
            unindexed_triggers.extend((row_id, trigger) for trigger in claims["triggers"])
        unindexed_calls.extend((row_id, call) for call in claims["calls"])
    params["unindexed_members"] = json.dumps(unindexed_members)
    member_ids = f"""
        WITH p(request,attempt,card) AS (VALUES (:request,:attempt,:card))
        SELECT r.message_id FROM p {scoped_relation_join('card', 'p.card')}
        UNION SELECT value FROM json_each(:unindexed_members)
    """
    rows = f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE id IN ({member_ids})"
    cards = await tx.fetch_all(f"{rows} AND type='native_subagent' ORDER BY seq", params)
    if not cards:
        raise NativeDetailError("conflicting_native_identity")
    anchor_row = await tx.fetch_one(f"{rows} AND seq=:anchor", params)
    if anchor_row is None:
        raise NativeDetailError("conflicting_native_identity")
    output = f"{rows} AND type IN ({_WORK_OUTPUT})"
    if association.kind == "command":
        if after_seq is None and audit_through_seq is None:
            audit_through_seq = cards[-1][0]
        elif after_seq is None or audit_through_seq is None or all(row[0] != audit_through_seq for row in cards):
            raise NativeDetailError("invalid_detail_cursor")
        assert audit_through_seq is not None
        # Keep membership fixed when an old invocation acquires evidence
        # after its opening seq has already been passed by the reader.
        params["audit_through_seq"] = audit_through_seq
        params["unindexed_triggers"] = json.dumps(unindexed_triggers)
        params["unindexed_calls"] = json.dumps(unindexed_calls)
        output = (
            f"""WITH triggers(value) AS MATERIALIZED (
                SELECT t.value FROM ({member_ids}) cards
                CROSS JOIN messages card ON card.id=cards.message_id
                CROSS JOIN message_runtime_relations t ON t.message_id=card.id AND t.relation='trigger'
                WHERE card.type='native_subagent' AND card.seq<=:audit_through_seq
                UNION
                SELECT json_extract(t.value,'$[1]') FROM json_each(:unindexed_triggers) t
                CROSS JOIN messages card ON card.id=json_extract(t.value,'$[0]')
                WHERE card.type='native_subagent' AND card.seq<=:audit_through_seq
            ), p(request,attempt) AS (VALUES (:request,:attempt))
            SELECT {_MESSAGE_COLUMNS} FROM messages WHERE type IN ('tool_use','tool_result','tool_patch')
            AND id IN (
                SELECT r.message_id FROM triggers t CROSS JOIN p {scoped_relation_join('call', 't.value')}
                UNION SELECT json_extract(c.value,'$[0]') FROM json_each(:unindexed_calls) c
                    JOIN triggers t ON t.value=json_extract(c.value,'$[1]')
            )"""
        )
    elif audit_through_seq is not None:
        raise NativeDetailError("invalid_detail_cursor")
    cursor_row = None
    if after_seq is not None:
        cursor_row = await tx.fetch_one(f"{output} AND seq=:after", {**params, "after": after_seq})
        if cursor_row is None:
            raise NativeDetailError("invalid_detail_cursor")
    page = await tx.fetch_all(
        f"{output} AND seq>:after ORDER BY seq LIMIT :limit",
        {**params, "after": -1 if after_seq is None else after_seq, "limit": limit + 1},
    )
    # Verify the anchor, card and cursor with the same relation reader as the
    # transcript. Off-page conflicts and missing opening facts fail the read.
    selected = {row[0]: row for row in (anchor_row, cursor_row, *cards, *page[:limit]) if row is not None}
    verified = {row["seq"]: history_message(row) for row in await _read_history_rows(
        tx, session_id, list(selected.values()), tool_context=tool_context if page else None,
        # Forward pages carry their predecessor state. Only rows actually
        # delivered by the browser projection can apply changes inside a page.
        context_before_seq=page[0][0] if page else None)}
    messages = [verified[row[0]] for row in page[:limit]]
    card_metadata = verified[cards[-1][0]].runtime_metadata
    assert card_metadata is not None and card_metadata.record is not None
    record = card_metadata.record
    work = record.work
    assert work is not None
    source = record.source
    subject = child_key(source) if work.kind != "command" else None
    fields: dict[str, Any] = {"status": "unknown"}
    for row in cards:
        observation = verified[row[0]]
        metadata = observation.runtime_metadata
        assert metadata is not None and metadata.record is not None
        details = observation.tool_input or {}
        patch = {key: value for key, value in details.items()
                 if value is not None and value != ""}
        if (phase := metadata.record.observation) is not None:
            patch["status"] = phase.status
            patch["stop_reason"] = phase.stop_reason
            patch.update(phase.presentation or {})
        elif fields["status"] in {"completed", "failed", "cancelled", "interrupted"}:
            patch.pop("status", None)
        fields.update(patch)
    fields.update({
        "card_id": work.card_id,
        "task_id": subject[0] if subject is not None else work.card_id,
        "tool_call_id": work.trigger_tool_call_id,
        "runtime_metadata": card_metadata,
    })
    if isinstance(source, CodexRecordSource) and subject is not None and source.item_id is None:
        fields.update(native_thread_id=source.thread_id, native_turn_id=source.turn_id, parent_thread_id=source.parent_thread_id)
    return NativeDetailPage(anchor_seq=anchor.seq, child=SubagentRun.model_validate(fields),
        availability="available" if messages or cursor_row is not None else "not_collected",
        messages=messages, next_after_seq=messages[-1].seq if messages else None,
        has_more=len(page) > limit, audit_through_seq=audit_through_seq)
