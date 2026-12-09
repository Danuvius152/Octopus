"""History reads resolve off-page runtime evidence within their read budget."""

import json
import sqlite3
from contextlib import closing

import pytest

from server.db.schema import CURRENT_VERSION
from server.routers.sessions import get_session
from server.runtime_record_reads import (
    RuntimeRecordError,
    RuntimeRecordReadBudgetExceeded,
)
from server.storage_verification import verify_main, verify_storage
from tests.storage_publication_support import (
    ACP_ROOT,
    retained_runtime_metadata,
    save_runtime_message,
)
from tests.storage_publication_support import installation as installation
from tests.storage_publication_support import versioned_runtime as versioned_runtime


@pytest.mark.parametrize("damage", [None, "wrong-target", "unrelated-pending"])
async def test_codex_pending_work_keeps_its_target_when_the_child_turn_binds(versioned_runtime, damage):
    from dataclasses import asdict

    from server.harness.codex_output import CodexNativeOutput

    installation, database, _, owner = versioned_runtime
    output = CodexNativeOutput("request", "attempt", "root", "root-turn")
    pending, = output.observe("item/completed", {"threadId": "root", "turnId": "root-turn",
        "item": {"type": "subAgentActivity", "id": "spawn", "kind": "started", "agentThreadId": "child"}})
    other, = output.observe("item/completed", {"threadId": "root", "turnId": "root-turn",
        "item": {"type": "subAgentActivity", "id": "other", "kind": "started", "agentThreadId": "other-child"}})
    bound, = output.observe("turn/started", {"threadId": "child", "turn": {"id": "child-turn"}})
    assert pending.subagent.card_id == bound.subagent.card_id
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        for seq, event in ((3, pending), (4, bound), (5, other)):
            payload = asdict(event.subagent)
            payload.pop("runtime_metadata")
            if damage == "wrong-target" and seq == 3:
                payload["native_thread_id"] = "another-child"
            source = {"kind": "codex", **event.runtime_metadata["native"]}
            save_runtime_message(stored, seq, "system", "native_subagent", retained_runtime_metadata(
                source, work={"card_id": event.subagent.card_id}), inputs=payload)
        if damage == "unrelated-pending":
            stored.execute("UPDATE messages SET tool_input='[]' WHERE session_id='original' AND seq=5")
    if damage == "wrong-target":
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 4)
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
        return
    first = await database.read_message_detail("original", owner, 3)
    assert first.runtime_metadata.record.source.thread_id == "root"
    assert first.tool_input["native_thread_id"] == "child" and first.tool_input["native_turn_id"] is None
    last = await database.read_message_detail("original", owner, 4)
    assert last.tool_input["native_turn_id"] == "child-turn"
    assert last.runtime_metadata.record.work == first.runtime_metadata.record.work
    if damage == "unrelated-pending":
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 5)
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
        return
    assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION


async def test_nested_codex_pending_cards_do_not_supply_their_parents_generation(versioned_runtime, monkeypatch):
    from dataclasses import asdict

    from server.db.transaction import TransactionCursor
    from server.harness.codex_output import CodexNativeOutput

    installation, database, _, owner = versioned_runtime
    output = CodexNativeOutput("request", "attempt", "root", "root-turn")
    output.observe("item/completed", {"threadId": "root", "turnId": "root-turn",
        "item": {"type": "subAgentActivity", "id": "first-spawn", "kind": "started", "agentThreadId": "parent"}})
    parent, = output.observe("turn/started", {"threadId": "parent", "turn": {"id": "parent-turn"}})
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        for seq in range(4, 132):
            pending, = output.observe("item/completed", {"threadId": "parent", "turnId": "parent-turn",
                "item": {"type": "subAgentActivity", "id": f"spawn-{seq}", "kind": "started",
                         "agentThreadId": f"child-{seq}", "prompt": "x" * (128 * 1024)}})
            payload = asdict(pending.subagent)
            payload.pop("runtime_metadata")
            save_runtime_message(stored, seq, "system", "native_subagent", retained_runtime_metadata(
                {"kind": "codex", **pending.runtime_metadata["native"]},
                work={"card_id": pending.subagent.card_id, "parent_card_id": parent.subagent.card_id}), inputs=payload)
        child, = output.observe("turn/started", {"threadId": "child-4", "turn": {"id": "child-turn"}})
        for seq, event, work in ((3, parent, {}), (132, child, {"parent_card_id": parent.subagent.card_id})):
            payload = asdict(event.subagent)
            payload.pop("runtime_metadata")
            save_runtime_message(stored, seq, "system", "native_subagent", retained_runtime_metadata(
                {"kind": "codex", **event.runtime_metadata["native"]},
                work={"card_id": event.subagent.card_id, **work}), inputs=payload)
    fetchall = TransactionCursor.fetchall
    sizes = []

    async def measured(cursor):
        rows = await fetchall(cursor)
        sizes.append(sum(len(value) for row in rows for value in row if isinstance(value, (str, bytes))))
        return rows

    monkeypatch.setattr(TransactionCursor, "fetchall", measured)
    assert (await database.read_message_detail("original", owner, 3)).seq == 3
    assert sum(sizes) < 8 * 1024
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE messages SET tool_input='[]' WHERE session_id='original' AND seq=5")
    assert (await database.read_message_detail("original", owner, 3)).seq == 3
    assert (await database.read_message_detail("original", owner, 132)).seq == 132
    with pytest.raises(RuntimeRecordError):
        await database.read_message_detail("original", owner, 5)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


@pytest.mark.parametrize("older_cards", ["valid", "duplicate-turn", "duplicate-turn-on-same-thread"])
async def test_codex_history_page_bounds_generation_lookup_work(versioned_runtime, older_cards):
    installation, database, _, _ = versioned_runtime
    card_count = 10_000
    limit = 500

    def metadata(seq):
        thread = "shared" if older_cards == "duplicate-turn-on-same-thread" else f"child-{seq}"
        source = {"kind": "codex", "thread_id": thread, "turn_id": f"turn-{seq}",
                  "root_thread_id": "root", "root_turn_id": "root-turn"}
        raw = json.dumps(retained_runtime_metadata(source, work={"card_id": f"card-{seq}"}))
        if older_cards != "valid" and seq < card_count + 3 - limit:
            raw = raw.replace('"turn_id":', '"turn_id": "other-old-turn", "turn_id":')
        return raw

    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        stored.executemany(
            "INSERT INTO messages(session_id,seq,role,type,runtime_metadata) "
            "VALUES('original',?,'system','native_subagent',?)",
            ((seq, metadata(seq)) for seq in range(3, card_count + 3)),
        )

    steps = 0

    def count_sqlite_work():
        nonlocal steps
        steps += 1_000
        return steps > 5_000_000

    await database.conn.set_progress_handler(count_sqlite_work, 1_000)
    try:
        page = await database.load_messages("original", limit=limit, newest_first=True)
    finally:
        await database.conn.set_progress_handler(None, 0)
    assert len(page) == limit
    assert page[-1]["runtime_metadata"]["record"]["work"]["card_id"] == f"card-{card_count + 2}"
    assert 0 < steps <= 5_000_000


@pytest.mark.parametrize("damage", ["duplicate-turn-first", "duplicate-turn-last", "unrelated-turn",
                                    "oversized-integer", "deep-extension", "utf16-deep-extension", "utf32-deep-extension"])
async def test_codex_generation_lookup_keeps_ambiguous_off_page_claims(versioned_runtime, damage):
    installation, database, _, owner = versioned_runtime
    source = {"kind": "codex", "thread_id": "child", "turn_id": "child-turn",
              "root_thread_id": "root", "root_turn_id": "root-turn"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        save_runtime_message(stored, 3, "system", "native_subagent",
                              retained_runtime_metadata(source, work={"card_id": "card"}))
        save_runtime_message(stored, 4, "system", "native_subagent",
                              retained_runtime_metadata(source, work={"card_id": "other"}))
        peer = retained_runtime_metadata(source, work={"card_id": "other"})
        raw = json.dumps(peer)
        declaration = '"turn_id": "child-turn"'
        other = '"turn_id": "other-turn"'
        if damage in {"duplicate-turn-first", "duplicate-turn-last", "unrelated-turn"}:
            turns = {
                "duplicate-turn-first": declaration + ", " + other,
                "duplicate-turn-last": other + ", " + declaration,
                "unrelated-turn": other,
            }
            raw = raw.replace(declaration, turns[damage])
        else:
            extension = "9" * 4301 if damage == "oversized-integer" else "[" * 10_000 + "0" + "]" * 10_000
            raw = '{"extension":' + extension + "," + raw[1:]
        encoding = {"utf16-deep-extension": "utf-16-le", "utf32-deep-extension": "utf-32"}.get(damage)
        stored.execute("UPDATE messages SET runtime_metadata=? WHERE session_id='original' AND seq=4",
                       (raw.encode(encoding) if encoding else raw,))
    if damage == "unrelated-turn":
        assert (await database.read_message_detail("original", owner, 3)).seq == 3
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
        return
    with pytest.raises(RuntimeRecordError):
        await database.read_message_detail("original", owner, 3)
    with pytest.raises(RuntimeRecordError):
        await database.load_messages("original", limit=1, max_seq=3, newest_first=True)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


@pytest.mark.parametrize("scope_match", [False, True])
async def test_history_scope_matching_does_not_multiply_ambiguous_claims(versioned_runtime, scope_match):
    installation, database, _, _ = versioned_runtime
    metadata = retained_runtime_metadata(ACP_ROOT, tool="call")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "tool", "tool_patch", metadata,
                              content={"mode": "snapshot", "name": "Tool"})
        save_runtime_message(stored, 4, "tool", "tool_patch", metadata,
                              content={"mode": "update", "raw_output": False})
        declarations = [
            json.dumps(field) + ": " + json.dumps(f"{field}-{index % 3000}")
            for field in ("request_id", "attempt_id") for index in range(6000)
        ]
        declarations.append('"request_id": "request"')
        if scope_match:
            declarations.append('"attempt_id": "attempt"')
        raw = "{" + ",".join(declarations) + ',"tool_call_id":"call","record":' + json.dumps(metadata["record"]) + "}"
        stored.execute(
            "INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
            "VALUES('original',5,'tool','tool_patch','{}',?)", (raw,),
        )
    steps = 0

    def count_sqlite_work():
        nonlocal steps
        steps += 1_000
        return steps > 100_000

    await database.conn.set_progress_handler(count_sqlite_work, 1_000)
    try:
        if scope_match:
            with pytest.raises(RuntimeRecordError):
                await database.load_messages("original", limit=1, max_seq=4, newest_first=True)
        else:
            page = await database.load_messages("original", limit=1, max_seq=4, newest_first=True)
            assert [message["seq"] for message in page] == [4]
    finally:
        await database.conn.set_progress_handler(None, 0)
    assert steps <= 100_000


async def test_deep_page_metadata_budget_refuses_read_without_stopping_storage(versioned_runtime):
    installation, database, _, _ = versioned_runtime
    metadata = retained_runtime_metadata(ACP_ROOT, tool="call")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "tool", "tool_patch", metadata,
                              content={"mode": "snapshot", "name": "Tool"})
        save_runtime_message(stored, 4, "tool", "tool_patch", metadata,
                              content={"mode": "update", "raw_output": False})
        unrelated = json.dumps({**metadata, "request_id": "unrelated"})
        deep = unrelated[:-1] + ',"extension":' + "[" * 100_000 + "0" + "]" * 100_000 + "}"
        stored.executemany(
            "INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
            "VALUES('original',?,'tool','tool_patch','{}',?)",
            ((seq, deep) for seq in range(5, 69)),
        )
    with pytest.raises(RuntimeRecordReadBudgetExceeded, match="runtime_record_read_budget_exceeded"):
        await database.load_messages("original", limit=1, max_seq=4, newest_first=True)
    assert (await database.load_messages("original", limit=1))[0]["seq"] == 2
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("DELETE FROM messages WHERE session_id='original' AND seq>=5")
    assert (await database.load_messages("original", limit=1, newest_first=True))[0]["seq"] == 4


@pytest.mark.parametrize("damage", ["bare-result", "patch-input-array", "nested-nonfinite", "overflow",
                                    "duplicate-mode", "nonfinite-input", "duplicate-nested-input", "trailing-nul"])
async def test_patch_cannot_use_invalid_off_page_tool_evidence(versioned_runtime, damage):
    installation, database, _, owner = versioned_runtime
    metadata = retained_runtime_metadata(ACP_ROOT, tool="call")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        if damage == "bare-result":
            save_runtime_message(stored, 3, "tool", "tool_result", metadata)
        else:
            save_runtime_message(stored, 3, "tool", "tool_patch", metadata,
                                  content={"mode": "snapshot", "name": "Tool"},
                                  inputs=[] if damage == "patch-input-array" else None)
        if damage in {"nested-nonfinite", "overflow"}:
            value = "[NaN]" if damage == "nested-nonfinite" else "1e999"
            stored.execute("UPDATE messages SET content=? WHERE session_id='original' AND seq=3",
                           ('{"mode":"snapshot","name":"Tool","raw_output":' + value + "}",))
        if damage == "duplicate-mode":
            stored.execute("UPDATE messages SET content=? WHERE session_id='original' AND seq=3",
                           ('{"mode":"update","mode":"snapshot","name":"Tool"}',))
        if damage in {"nonfinite-input", "duplicate-nested-input"}:
            raw = '{"input":[NaN]}' if damage == "nonfinite-input" else '{"input":{"key":0,"key":1}}'
            stored.execute("UPDATE messages SET tool_input=? WHERE session_id='original' AND seq=3", (raw,))
        if damage == "trailing-nul":
            stored.execute("UPDATE messages SET tool_input=? WHERE session_id='original' AND seq=3",
                           ("{}\x00garbage",))
        save_runtime_message(stored, 4, "tool", "tool_patch", metadata, content={"mode": "update", "raw_output": False})
    for seq in (3, 4):
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, seq)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


async def test_saved_call_rejects_an_invalid_off_page_update(versioned_runtime):
    installation, database, _, owner = versioned_runtime
    metadata = retained_runtime_metadata(ACP_ROOT, tool="call")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "tool", "tool_patch", metadata,
                              content={"mode": "snapshot", "name": "Tool"})
        stored.execute(
            "INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
            "VALUES('original',4,'tool','tool_patch',?,?)",
            ('{"mode":"update","raw_output":1e999}', json.dumps(metadata)),
        )
        save_runtime_message(stored, 5, "tool", "tool_patch", metadata, content={"mode": "update", "raw_output": 0})
    with pytest.raises(RuntimeRecordError, match="invalid_runtime_record"):
        await database.read_message_detail("original", owner, 5)


@pytest.mark.parametrize("valid", [False, True])
async def test_off_page_card_uses_complete_json_keys(versioned_runtime, valid):
    installation, database, _, owner = versioned_runtime
    parent_source = ACP_ROOT | {"session_id": "native-parent"}
    child_source = ACP_ROOT | {"session_id": "native-child", "parent_session_id": "native-parent"}
    inputs = {"card_id\x00suffix": "wrong" if valid else "parent", "card_id": "parent" if valid else "wrong"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "system", "native_subagent",
                              retained_runtime_metadata(parent_source, work={"card_id": "parent"}), inputs=inputs)
        save_runtime_message(stored, 4, "system", "native_subagent", retained_runtime_metadata(
            child_source, work={"card_id": "child", "parent_card_id": "parent"}))
    if valid:
        assert (await database.read_message_detail("original", owner, 4)).seq == 4
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
    else:
        for seq in (3, 4):
            with pytest.raises(RuntimeRecordError):
                await database.read_message_detail("original", owner, seq)
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)


@pytest.mark.parametrize("versioned", [False, True])
async def test_publication_classifies_terminal_version_without_sqlite_json_paths(versioned_runtime, versioned):
    installation, database, _, owner = versioned_runtime
    answer = ({"version": 1, "source": ACP_ROOT, "attempt_id": "attempt", "message_seqs": []} if versioned
              else {"version\x00extra": 1, "thread_id": "root", "turn_id": "turn", "message_seqs": []})
    terminal = {"kind": "outcome", "status": "success", "request_id": "request", "final_answer": answer}
    inputs = {"attempt_context": {"request_id": "request", "attempt_id": "attempt"}}
    if versioned:
        terminal["extension"] = float("nan")
        with closing(sqlite3.connect(installation.db_path)) as stored, stored:
            save_runtime_message(stored, 3, "system", "result", None, content=terminal, inputs=inputs, terminal="request")
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 3)
        assert (await database.read_session_result("original", "request")).missing == "answer_reference_invalid"
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
    else:
        await database.append_message("original", 3, "system", "result", terminal, tool_input=inputs,
                                      terminal_request_id="request")
        assert (await database.read_message_detail("original", owner, 3)).seq == 3
        assert (await database.read_session_result("original", "request")).missing is None
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION


@pytest.mark.parametrize("damage", ["cross-item", "user-result", "missing-call", "missing-item"])
async def test_patch_anchor_requires_original_item_and_tool_role(versioned_runtime, damage):
    installation, database, _, owner = versioned_runtime
    source = {"kind": "codex", "thread_id": "root", "root_thread_id": "root", "turn_id": "turn", "root_turn_id": "turn"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        anchor = retained_runtime_metadata(source | {"item_id": "a"}, tool="call")
        if damage == "missing-item":
            anchor["record"]["source"] = source
        if damage in {"cross-item", "missing-item"}:
            save_runtime_message(stored, 3, "tool", "tool_patch", anchor, content={"mode": "snapshot", "name": "Tool"})
        else:
            if damage == "missing-call":
                del anchor["tool_call_id"]
            save_runtime_message(stored, 3, "user" if damage == "user-result" else "tool", "tool_result", anchor,
                                  content="Saved tool result")
        save_runtime_message(stored, 4, "tool", "tool_patch", retained_runtime_metadata(
            source | {"item_id": "b" if damage == "cross-item" else "a"}, tool="call"),
            content={"mode": "update", "raw_output": False})
    if damage == "cross-item":
        assert (await database.read_message_detail("original", owner, 3)).seq == 3
    else:
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 3)
    with pytest.raises(RuntimeRecordError):
        await database.read_message_detail("original", owner, 4)
    with pytest.raises(RuntimeRecordError):
        await database.read_message_export("original", owner)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


@pytest.mark.parametrize("calls", [("focus", "other"), ("other", "focus"), ("other",), (r"focus",)])
async def test_related_tool_lookup_preserves_duplicate_and_escaped_claims(versioned_runtime, calls):
    installation, database, _, owner = versioned_runtime
    focus = retained_runtime_metadata(ACP_ROOT, tool="focus")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Open"})
        save_runtime_message(stored, 4, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Conflict"})
        fields = json.dumps({key: value for key, value in focus.items() if key != "tool_call_id"})[1:]
        claim = ",".join(r'"tool_\u0063all_id":' + json.dumps(call) for call in calls)
        stored.execute("UPDATE messages SET runtime_metadata=? WHERE session_id='original' AND seq=4",
                       ("{" + claim + "," + fields,))
        save_runtime_message(stored, 5, "tool", "tool_patch", focus, content={"mode": "update", "raw_output": 0})
    if calls == ("other",):
        assert (await database.read_message_detail("original", owner, 5)).seq == 5
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
    else:
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 5)
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)


@pytest.mark.parametrize("damage", ["truncated", "nul", "invalid utf8"])
async def test_history_reads_reject_unindexable_off_page_tool_claim(versioned_runtime, damage):
    installation, database, _, owner = versioned_runtime
    focus = retained_runtime_metadata(ACP_ROOT, tool="focus")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "tool", "tool_patch", focus,
                              content={"mode": "snapshot", "name": "Open"})
        save_runtime_message(stored, 4, "tool", "tool_patch", focus,
                              content={"mode": "update", "raw_output": False})
        raw = json.dumps(focus).encode()
        damaged = {
            "truncated": raw[:-1], "nul": raw + b"\x00garbage",
            "invalid utf8": raw.replace(b'"focus"', b'"focu\xff"'),
        }[damage]
        stored.execute(
            "INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
            "VALUES('original',5,'tool','tool_patch','{}',CAST(? AS TEXT))", (damaged,),
        )
    with pytest.raises(RuntimeRecordError, match="invalid_runtime_record"):
        await database.load_messages("original", limit=1, max_seq=4, newest_first=True)
    with pytest.raises(RuntimeRecordError, match="invalid_runtime_record"):
        await database.read_message_detail("original", owner, 4)


@pytest.mark.parametrize("has_index_keys", [False, True])
async def test_unindexable_history_budget_is_checked_before_decoding(versioned_runtime, monkeypatch, has_index_keys):
    from server.db.native_details import read_native_details
    from server.db.transaction import Transaction
    from server.runtime_record_reads import runtime_relation_keys

    installation, database, _, owner = versioned_runtime
    focus = retained_runtime_metadata(ACP_ROOT, tool="focus")
    legacy = {"request_id": "old", "attempt_id": "old", "native": {
        "root_thread_id": "root", "root_turn_id": "root-turn", "thread_id": "child", "turn_id": "child-turn",
    }}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Open"})
        save_runtime_message(stored, 4, "tool", "tool_patch", focus, content={"mode": "update", "raw_output": False})
        save_runtime_message(stored, 5, "assistant", "text", legacy, content="Saved child")
        for seq in range(6, 16):
            is_tool = has_index_keys and seq < 11
            identity = json.dumps(focus if is_tool else legacy).encode()[:-1] if has_index_keys else b"{"
            prefix = b"," if has_index_keys else b""
            raw = identity + prefix + b'"undecodable":"' + b"x" * (128 * 1024)
            if has_index_keys:
                raw += b'\xff"}'
            stored.execute("INSERT INTO messages(session_id,seq,role,type,runtime_metadata,content) "
                           "VALUES('original',?,?,?,CAST(? AS TEXT),?)", (seq, "tool" if is_tool else "assistant",
                           "tool_patch" if is_tool else "text", raw,
                           '{"mode":"update","raw_output":false}' if is_tool else '"Output"'))
        if has_index_keys:
            assert stored.execute("SELECT count(*) FROM message_runtime_relations WHERE session_id='original' "
                                  "AND seq BETWEEN 6 AND 15 AND relation IN ('call','legacy_output')").fetchone() == (10,)

    decoded_bytes = 0
    def checked_decoder(raw, *args):
        nonlocal decoded_bytes
        if b'"undecodable"' in raw:
            decoded_bytes += len(raw)
        return runtime_relation_keys(raw, *args)

    returned_bytes = 0
    fetch_all = Transaction.fetch_all
    async def checked_fetch(tx, *args, **kwargs):
        nonlocal returned_bytes
        rows = await fetch_all(tx, *args, **kwargs)
        returned_bytes += sum(len(value) for row in rows for value in row
                              if isinstance(value, bytes) and b'"undecodable"' in value)
        return rows

    await database.conn.create_function("octopus_runtime_relation_keys", 5, checked_decoder, deterministic=True)
    monkeypatch.setattr(Transaction, "fetch_all", checked_fetch)
    with pytest.raises(RuntimeRecordReadBudgetExceeded):
        await database.read_message_detail("original", owner, 4)
    async with database.transaction() as tx:
        with pytest.raises(RuntimeRecordReadBudgetExceeded):
            await read_native_details(tx, "original", owner, 5, after_seq=None, limit=1)
    assert (decoded_bytes, returned_bytes) == (0, 0)
    assert (await database.load_messages("original", limit=1))[0]["seq"] == 2


@pytest.mark.parametrize("encoding", [None, "utf-8", "utf-16-le"])
async def test_off_page_binding_expands_history_to_its_generation(versioned_runtime, encoding):
    installation, database, _, owner = versioned_runtime
    root = {"kind": "codex", "thread_id": "root", "turn_id": "root-turn",
            "root_thread_id": "root", "root_turn_id": "root-turn", "item_id": "spawn"}
    child = {**root, "thread_id": "child", "turn_id": "child-turn", "parent_thread_id": "root"}
    child.pop("item_id")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        save_runtime_message(stored, 3, "system", "native_subagent",
                              retained_runtime_metadata(root, work={"card_id": "card"}),
                              inputs={"native_thread_id": "child", "parent_thread_id": "root"})
        save_runtime_message(stored, 4, "system", "native_subagent",
                              retained_runtime_metadata(child, work={"card_id": "card"}))
        raw = json.dumps(retained_runtime_metadata(child, work={"card_id": "card"}))
        stored.execute("UPDATE messages SET runtime_metadata=? WHERE session_id='original' AND seq=4",
                       (raw.encode(encoding) if encoding else raw,))
    assert (await database.read_message_detail("original", owner, 3)).seq == 3
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 5, "system", "native_subagent",
                              retained_runtime_metadata(child, work={"card_id": "other"}))
    with pytest.raises(RuntimeRecordError, match="invalid_runtime_record"):
        await database.read_message_detail("original", owner, 3)


async def test_same_call_updates_do_not_load_off_page_bodies(versioned_runtime, monkeypatch):
    from server.db.transaction import TransactionCursor

    installation, database, _, owner = versioned_runtime
    focus = retained_runtime_metadata(ACP_ROOT, tool="focus")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Open"})
        update = json.dumps({"mode": "update", "raw_output": "x" * (128 * 1024)})
        stored.executemany("INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
                           "VALUES('original',?,'tool','tool_patch',?,?)",
                           ((seq, update, json.dumps(focus)) for seq in range(4, 132)))
        save_runtime_message(stored, 132, "tool", "tool_patch", focus, content={"mode": "update", "raw_output": 0})
    fetchall = TransactionCursor.fetchall
    returned = []

    async def measured(cursor):
        rows = await fetchall(cursor)
        returned.extend(len(value) for row in rows for value in row if isinstance(value, (str, bytes)))
        return rows

    monkeypatch.setattr(TransactionCursor, "fetchall", measured)
    assert (await database.read_message_detail("original", owner, 132)).seq == 132
    assert sum(returned) < 128 * 1024


async def test_large_runtime_history_pages_and_verifies_with_batch_relationships(versioned_runtime, monkeypatch):
    from server.db.transaction import TransactionCursor

    installation, _, manager, owner = versioned_runtime
    count = 35_000
    body = json.dumps({"mode": "snapshot", "name": "Original tool"})
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.executemany(
            "INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
            "VALUES('original',?,'tool','tool_patch',?,?)",
            ((seq, body, json.dumps(retained_runtime_metadata(ACP_ROOT, tool=f"call-{seq}")))
             for seq in range(3, count + 3)),
        )
        save_runtime_message(stored, count + 3, "tool", "tool_patch",
                              retained_runtime_metadata(ACP_ROOT, tool="call-3"),
                              content={"mode": "update", "raw_output": False})
    fetchall = TransactionCursor.fetchall
    returned = []

    async def measured(cursor):
        rows = await fetchall(cursor)
        returned.append((len(rows), sum(len(value) for row in rows for value in row if isinstance(value, (str, bytes)))))
        return rows

    monkeypatch.setattr(TransactionCursor, "fetchall", measured)
    detail = await manager.db.read_message_detail("original", owner, count + 3)
    assert detail.seq == count + 3
    assert sum(rows for rows, _ in returned) < 8
    assert sum(size for _, size in returned) < 8 * 1024
    returned.clear()
    page = await get_session(manager, "original", user_id=owner, view="full")
    assert len(page.messages) == 200 and page.has_more_messages
    assert sum(rows for rows, _ in returned) < 220
    assert sum(size for _, size in returned) < 128 * 1024
    assert page.messages[-1].model_dump()["content"] == {"mode": "update", "raw_output": False}
    with closing(sqlite3.connect(installation.db_path)) as stored:
        traces = []
        stored.set_trace_callback(traces.append)
        assert verify_main(stored) == CURRENT_VERSION
    assert len(traces) < 200


async def test_work_pages_fetch_related_identity_without_body_bytes(versioned_runtime, monkeypatch):
    from server.db.transaction import TransactionCursor

    installation, database, _, _ = versioned_runtime
    parent = {"card_id": "parent"}
    child = {"card_id": "child", "parent_card_id": "parent"}
    parent_source = ACP_ROOT | {"session_id": "native-parent"}
    child_source = ACP_ROOT | {"session_id": "child", "parent_session_id": "native-parent"}
    parent_meta = retained_runtime_metadata(parent_source, work=parent)
    child_meta = retained_runtime_metadata(child_source, work=child)
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "system", "native_subagent", parent_meta)
        save_runtime_message(stored, 4, "system", "native_subagent", child_meta)
        large = json.dumps("x" * (128 * 1024))
        stored.executemany(
            "INSERT INTO messages(session_id,seq,role,type,content,tool_input,runtime_metadata) "
            "VALUES('original',?,'assistant','text',?,?,?)",
            ((seq, large, json.dumps({"details": "x" * (8 * 1024)}), json.dumps(parent_meta if seq % 2 else child_meta))
             for seq in range(5, 133)),
        )
        save_runtime_message(stored, 133, "system", "native_subagent", child_meta)

    fetchall = TransactionCursor.fetchall
    sizes = []

    async def measured(cursor):
        rows = await fetchall(cursor)
        sizes.append(sum(len(value) for row in rows for value in row if isinstance(value, (str, bytes))))
        return rows

    monkeypatch.setattr(TransactionCursor, "fetchall", measured)
    for anchor in (133, 4):
        sizes.clear()
        page = await database.load_messages("original", limit=1, max_seq=anchor, newest_first=True)
        assert [row["seq"] for row in page] == [anchor]
        assert sum(sizes) < 128 * 1024


@pytest.mark.parametrize("same_card", [False, True])
async def test_patch_lookup_filters_other_calls_before_parsing_snapshot_bodies(versioned_runtime, same_card, monkeypatch):
    from server import runtime_record_reads
    from server.db.transaction import TransactionCursor

    installation, database, _, owner = versioned_runtime
    source = ACP_ROOT | {"session_id": "child"} if same_card else ACP_ROOT
    evidence = {"work": {"card_id": "card"}} if same_card else {}
    focus = retained_runtime_metadata(source, tool="focus", **evidence)
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Tool"})
        if same_card:
            save_runtime_message(stored, 133, "system", "native_subagent", retained_runtime_metadata(source, **evidence))
        body = json.dumps({"mode": "snapshot", "name": "Unrelated", "raw_output": "x" * (128 * 1024)})
        stored.executemany(
            "INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
            "VALUES('original',?,'tool','tool_patch',?,?)",
            ((seq, body, json.dumps(retained_runtime_metadata(source, tool=f"other-{seq}", **evidence))) for seq in range(4, 132)),
        )
        save_runtime_message(stored, 132, "tool", "tool_patch", focus, content={"mode": "update", "raw_output": 0})
    parsed = []
    returned = []
    runtime_json = runtime_record_reads._runtime_json
    fetchall = TransactionCursor.fetchall

    def observed_json(raw):
        if raw is not None:
            parsed.append(len(raw))
        return runtime_json(raw)

    async def observed_fetchall(cursor):
        rows = await fetchall(cursor)
        returned.extend(len(value) for row in rows for value in row if isinstance(value, (str, bytes)))
        return rows

    monkeypatch.setattr(runtime_record_reads, "_runtime_json", observed_json)
    monkeypatch.setattr(TransactionCursor, "fetchall", observed_fetchall)
    patch = await database.read_message_detail("original", owner, 132)
    assert patch.model_dump()["content"] == {"mode": "update", "raw_output": 0}
    assert parsed and max(parsed) < 8 * 1024 and sum(returned) < 128 * 1024
