"""Resolve product references within one owned, read-only transcript snapshot.

There is no native history client here. Optional uncollected history and
unbound spawn observations are unavailable; malformed saved records fail the
query rather than pretending that necessary output was never collected.
"""

from __future__ import annotations

import json
from typing import Any

from ..models import (
    LegacyMessageContent,
    MessageContent,
    NativeDetailPage,
    RuntimeMetadata,
    SubagentRun,
)
from ..runtime_record_reads import SavedToolContext, history_message
from ..runtime_records import CodexRecordSource, child_key
from .projection import RecordProjection
from .sessions import _MESSAGE_COLUMNS, _read_history_rows
from .transaction import Transaction

_MESSAGE = RecordProjection(
    "seq", "role", "type", "content", "tool_name", "tool_input", "tool_use_id",
    "runtime_metadata", "is_error", ("session_id", "session_id_ref"), "cost", "attachments", "created_at",
)
_SCOPE = ("request_id", "attempt_id", "native.root_thread_id", "native.root_turn_id")
_TARGET = (*_SCOPE, "native.thread_id", "native.turn_id")
_WORK = ("request_id", "attempt_id", "record.work.card_id")
_WORK_OUTPUT = "'text','thinking','tool_use','tool_result','tool_patch','native_compaction'"


class NativeDetailError(ValueError):
    pass


def _message(row: Any) -> MessageContent:
    values = _MESSAGE.read(row)
    for key in ("content", "tool_input", "runtime_metadata", "attachments"):
        values[key] = json.loads(values[key]) if values[key] is not None else ([] if key == "attachments" else None)
    return MessageContent.model_validate(values)


def _scope(identity: RuntimeMetadata) -> tuple[str, ...]:
    assert identity.native is not None
    return identity.request_id, identity.attempt_id, identity.native.root_thread_id, identity.native.root_turn_id


def _where(paths: tuple[str, ...]) -> str:
    return " AND ".join(f"{_claim(path)}=?" for path in paths)


def _claim(path: str) -> str:
    # These paths locate rows. The relation reader checks the original
    # metadata, including claims SQLite cannot project safely.
    return f"json_extract(CASE WHEN json_valid(runtime_metadata) THEN runtime_metadata END,'$.{path}')"


async def read_native_details(
    tx: Transaction, session_id: str, user_id: str | None, anchor_seq: int,
    *, after_seq: int | None, limit: int, tool_context: SavedToolContext | None = None,
    audit_through_seq: int | None = None,
) -> NativeDetailPage:
    if await tx.fetch_one("SELECT id FROM sessions WHERE id=? AND user_id IS ?", (session_id, user_id)) is None:
        raise NativeDetailError("not_found")
    if await tx.fetch_one("SELECT seq FROM messages WHERE session_id=? GROUP BY seq HAVING COUNT(*)>1 LIMIT 1",
                          (session_id,)) is not None:
        raise NativeDetailError("duplicate_message_sequences")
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
    scope = _scope(identity)
    if not all(scope):
        raise NativeDetailError("invalid_native_identity")
    card = anchor.tool_input or {}
    if anchor.type == "native_subagent":
        thread = card.get("native_thread_id")
        card_id = card.get("card_id")
        if not isinstance(thread, str) or not thread or not isinstance(card_id, str) or not card_id:
            raise NativeDetailError("not_found")
        cursor = await tx.execute(
            f"SELECT {_MESSAGE} FROM messages WHERE session_id=? AND type='native_subagent' AND {_where(_SCOPE)} "
            "AND json_extract(tool_input,'$.card_id')=? ORDER BY seq", (session_id, *scope, card_id),
        )
        observations = [_message(record) for record in await cursor.fetchall()]
    else:
        if anchor.type not in {"text", "thinking", "tool_use", "tool_result"}:
            raise NativeDetailError("not_found")
        thread = source.thread_id
        if not thread or not source.turn_id:
            raise NativeDetailError("invalid_native_identity")
        cursor = await tx.execute(
            f"SELECT {_MESSAGE} FROM messages WHERE session_id=? AND type='native_subagent' AND {_where(_SCOPE)} "
            "AND json_extract(tool_input,'$.native_thread_id')=? AND json_extract(tool_input,'$.native_turn_id')=? ORDER BY seq",
            (session_id, *scope, thread, source.turn_id),
        )
        observations = [_message(record) for record in await cursor.fetchall()]
    if thread == source.root_thread_id:
        raise NativeDetailError("not_found")
    child_data: dict[str, Any] = dict(task_id=thread, native_thread_id=thread, status="unknown", runtime_metadata=identity)
    turns = set()
    if anchor.type != "native_subagent":
        turns.add(source.turn_id)
    for observation in observations:
        patch = observation.tool_input or {}
        if patch.get("native_thread_id") != thread:
            raise NativeDetailError("conflicting_native_identity")
        if patch.get("native_turn_id"):
            native = observation.runtime_metadata.native if observation.runtime_metadata else None
            if native is None or (native.thread_id, native.turn_id) != (thread, patch["native_turn_id"]):
                raise NativeDetailError("conflicting_native_identity")
            turns.add(patch["native_turn_id"])
        child_data.update({key: value for key, value in patch.items() if value is not None and value != ""})
        child_data["runtime_metadata"] = observation.runtime_metadata
    if len(turns) > 1:
        raise NativeDetailError("conflicting_native_identity")
    child = SubagentRun.model_validate(child_data)
    turn = next(iter(turns), None)
    if not turn:
        if after_seq is not None:
            raise NativeDetailError("invalid_detail_cursor")
        return NativeDetailPage(anchor_seq=anchor_seq, child=child, availability="not_collected")
    child.native_turn_id = turn
    target = (session_id, *scope, thread, turn)
    condition = f"session_id=? AND {_where(_TARGET)} AND type!='native_subagent'"
    if after_seq is not None:
        if await tx.fetch_one(f"SELECT seq FROM messages WHERE {condition} AND seq=?", (*target, after_seq)) is None:
            raise NativeDetailError("invalid_detail_cursor")
    available = await tx.fetch_one(f"SELECT seq FROM messages WHERE {condition} LIMIT 1", target) is not None
    cursor = await tx.execute(
        f"SELECT {_MESSAGE} FROM messages WHERE {condition} AND seq>? ORDER BY seq LIMIT ?",
        (*target, -1 if after_seq is None else after_seq, limit + 1),
    )
    rows = await cursor.fetchall()
    messages = [LegacyMessageContent.model_validate(_message(record).model_dump()) for record in rows[:limit]]
    return NativeDetailPage(anchor_seq=anchor_seq, child=child, availability="available" if available else "not_collected",
        messages=messages, next_after_seq=messages[-1].seq if messages else None, has_more=len(rows) > limit)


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
    params = (session_id, identity.request_id, identity.attempt_id, association.card_id)
    members = f"session_id=? AND {_where(_WORK)}"
    rows = f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE {members}"
    cards = await tx.fetch_all(f"{rows} AND type='native_subagent' ORDER BY seq", params)
    if not cards:
        raise NativeDetailError("conflicting_native_identity")
    anchor_row = await tx.fetch_one(f"{rows} AND seq=?", (*params, anchor.seq))
    if anchor_row is None:
        raise NativeDetailError("conflicting_native_identity")
    output = f"{rows} AND type IN ({_WORK_OUTPUT})"
    output_params: tuple[str | int, ...] = params
    if association.kind == "command":
        if after_seq is None and audit_through_seq is None:
            audit_through_seq = cards[-1][0]
        elif after_seq is None or audit_through_seq is None or all(row[0] != audit_through_seq for row in cards):
            raise NativeDetailError("invalid_detail_cursor")
        assert audit_through_seq is not None
        # Keep membership fixed when an old invocation acquires evidence
        # after its opening seq has already been passed by the reader.
        command_cards = f"FROM messages WHERE {members} AND type='native_subagent' AND seq<=?"
        output = (
            f"SELECT {_MESSAGE_COLUMNS} FROM messages WHERE session_id=? AND {_where(_WORK[:2])} "
            "AND type IN ('tool_use','tool_result','tool_patch') "
            f"AND {_claim('tool_call_id')} IN ("
            f"SELECT {_claim('record.work.trigger_tool_call_id')} {command_cards} "
            "UNION "
            f"SELECT {_claim('record.observation.audit_tool_call_id')} {command_cards})"
        )
        output_params = (*params[:3], *params, audit_through_seq, *params, audit_through_seq)
    elif audit_through_seq is not None:
        raise NativeDetailError("invalid_detail_cursor")
    cursor_row = None
    if after_seq is not None:
        cursor_row = await tx.fetch_one(f"{output} AND seq=?", (*output_params, after_seq))
        if cursor_row is None:
            raise NativeDetailError("invalid_detail_cursor")
    page = await tx.fetch_all(
        f"{output} AND seq>? ORDER BY seq LIMIT ?", (*output_params, -1 if after_seq is None else after_seq, limit + 1),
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
