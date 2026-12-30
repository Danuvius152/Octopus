"""Forks and history projections retain their original stored evidence."""

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

from server.db.schema import CURRENT_VERSION
from server.db.sessions import MessageExportError
from server.runtime_record_reads import (
    RuntimeRecordError,
)
from server.storage_verification import verify_main, verify_storage
from tests.storage_publication_support import (
    ACP_ROOT,
    retained_runtime_metadata,
    save_runtime_message,
)
from tests.storage_publication_support import installation as installation
from tests.storage_publication_support import versioned_runtime as versioned_runtime


async def _publish_copy(database, session_id, owner, seq):
    # The history transaction has committed, but public details still require
    # publication. Use the identical sequence on both sides of that boundary.
    with pytest.raises(MessageExportError, match="not_found"):
        await database.read_message_detail(session_id, owner, seq)
    await database.finish_rewind_fork(session_id, require_current_directory=lambda: None)


@pytest.mark.parametrize("versioned", [False, True])
@pytest.mark.parametrize("supplied_snapshot", [False, True])
async def test_fork_transaction_copies_original_runtime_records(versioned_runtime, versioned, supplied_snapshot):
    installation, database, _, owner = versioned_runtime
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        if versioned:
            save_runtime_message(stored, 3, "tool", "tool_patch", retained_runtime_metadata(ACP_ROOT, tool="call"),
                                  content={"mode": "snapshot", "name": "Tool"})
            stored.execute("UPDATE messages SET content=? WHERE session_id='original' AND seq=3",
                           ('{ "mode": "snapshot", "name": "Tool" }',))
        else:
            stored.execute("INSERT INTO messages(session_id,seq,role,type,content) "
                           "VALUES ('original',3,'assistant','text',?)", ('"legacy \\u539f"',))
        outcome = '{ "kind": "outcome", "request_id": "fork-proof", "status": "interrupted", "native_status": "interrupted" }'
        stored.execute("INSERT INTO messages(session_id,seq,role,type,content,terminal_request_id) "
                       "VALUES ('original',4,'system','result',?,'fork-proof')", (outcome,))
    if versioned:
        assert (await database.read_message_detail("original", owner, 3)).type == "tool_patch"
    snapshot = await database.snapshot_fork_messages("original", 4) if supplied_snapshot else None
    arguments = dict(fork_id="fork", name="Copy", working_dir=".", created_at="time", parent_id="original",
                     user_id=owner, backend="antigravity-cli", agent_id=None, credential_id=None, resume_id=None,
                     fork_after_seq=4, message_snapshot=snapshot)
    await database.create_fork_session(**arguments)
    assert await database.load_messages("fork") == await database.load_messages("original", max_seq=4)
    projection = ("SELECT seq,role,type,content,tool_input,runtime_metadata,terminal_request_id,created_at "
                  "FROM messages WHERE session_id=? AND seq<=4 ORDER BY seq")
    with closing(sqlite3.connect(installation.db_path)) as stored:
        original = stored.execute(projection, ("original",)).fetchall()
        assert stored.execute(projection, ("fork",)).fetchall() == original
        assert [(row[0], row[6]) for row in original] == [(2, None), (3, None), (4, "fork-proof")]
    if versioned:
        with closing(sqlite3.connect(installation.db_path)) as stored, stored:
            save_runtime_message(stored, 5, "tool", "tool_patch", retained_runtime_metadata(ACP_ROOT, tool="call"),
                                  content={"mode": "snapshot", "name": "Conflicting opening"})
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 3)
        await _publish_copy(database, "fork", owner, 3)
        assert (await database.read_message_detail("fork", owner, 3)).type == "tool_patch"
        assert (await database.read_session_result("fork", "fork-proof")).outcome.status == "interrupted"


async def test_fork_commits_frozen_relations_with_its_messages(versioned_runtime):
    from server.message_relations import verify_message_relations

    installation, database, _, owner = versioned_runtime
    origin = {**ACP_ROOT, "connection_generation": "connection"}
    original = retained_runtime_metadata(origin, tool="before")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "tool", "tool_patch", original, content={"mode": "snapshot", "name": "Open"})
    snapshot = await database.snapshot_fork_messages("original", 3)
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE messages SET runtime_metadata=? WHERE session_id='original' AND seq=3",
                       (json.dumps(retained_runtime_metadata(origin, tool="after")),))
        save_runtime_message(stored, 4, "tool", "tool_patch", original, content={"mode": "snapshot", "name": "run_command"})
        stored.execute("""CREATE TRIGGER reject_test_fork_relation BEFORE INSERT ON message_runtime_relations
                          WHEN NEW.session_id='frozen-fork' BEGIN SELECT RAISE(ABORT,'reject fork relation'); END""")

    arguments = dict(fork_id="frozen-fork", name="Copy", working_dir=".", created_at="time", parent_id="original",
                     user_id=owner, backend="antigravity-cli", agent_id=None, credential_id=None, resume_id=None,
                     fork_after_seq=3, message_snapshot=snapshot)
    with pytest.raises(sqlite3.IntegrityError, match="reject fork relation"):
        await database.create_fork_session(**arguments)
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        assert stored.execute("SELECT id FROM sessions WHERE id='frozen-fork'").fetchall() == []
        assert stored.execute("SELECT id FROM messages WHERE session_id='frozen-fork'").fetchall() == []
        verify_message_relations(stored)
        stored.execute("DROP TRIGGER reject_test_fork_relation")

    await database.create_fork_session(**arguments)
    await _publish_copy(database, "frozen-fork", owner, 3)
    assert (await database.read_message_detail("frozen-fork", owner, 3)).type == "tool_patch"
    with closing(sqlite3.connect(installation.db_path)) as stored:
        assert stored.execute(
            "SELECT value FROM message_runtime_relations WHERE session_id='frozen-fork' AND relation='call'",
        ).fetchall() == [("before",)]
        assert stored.execute("SELECT seq FROM message_relation_command_events WHERE session_id='frozen-fork'").fetchall() == []
        verify_message_relations(stored)


async def test_acp_competition_skips_other_tools_within_the_window(versioned_runtime, record_testsuite_property):
    from server.runtime_record_reads import _CommandQuery, command_launch_facts_query
    from server.runtime_records import ToolSourceKey

    installation, database, _, _ = versioned_runtime
    source = {**ACP_ROOT, "connection_generation": "connection"}
    scope = ToolSourceKey(("acp", "root", "group"), None, None, None, "connection", None)
    query = _CommandQuery(("request", "attempt", scope), 15_000, 20_000, 2, "selected")
    sql, params = command_launch_facts_query("original", [query], None)

    previous = 0
    for total in (0, 1_000, 10_000):
        with closing(sqlite3.connect(installation.db_path)) as stored, stored:
            stored.executemany(
                "INSERT INTO messages(session_id,seq,role,type,tool_name,runtime_metadata) "
                "VALUES('original',?,'assistant','tool_use','Read',?)",
                ((i + 3, json.dumps(retained_runtime_metadata(source, tool=f"read-{i}")))
                 for i in range(previous, total)),
            )
        previous = total
        steps = 0

        def count_steps():
            nonlocal steps
            steps += 100
            return 0

        await database.conn.set_progress_handler(count_steps, 100)
        try:
            async with database.transaction() as tx:
                assert await tx.fetch_all(sql, params) == []
        finally:
            await database.conn.set_progress_handler(None, 0)
        record_testsuite_property("acp_other_tools_in_window", json.dumps({"unrelated": total, "sqlite_steps": steps}))
        assert steps <= 3_000


async def test_command_window_events_follow_name_revisions_and_rebuild(versioned_runtime):
    from server.message_relations import (
        rebuild_message_relations,
        verify_message_relations,
    )

    installation, database, _, owner = versioned_runtime
    source = {**ACP_ROOT, "connection_generation": "connection"}
    focus = retained_runtime_metadata(source, tool="reused-call")
    with closing(sqlite3.connect(installation.db_path)) as stored:
        with stored:
            save_runtime_message(stored, 3, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Read"})
            save_runtime_message(stored, 4, "tool", "tool_patch", {**focus, "attempt_id": "other"},
                                  content={"mode": "snapshot", "name": "Other"})
            save_runtime_message(stored, 5, "tool", "tool_patch", focus, content={"mode": "update", "name": "run_command"})
            save_runtime_message(stored, 8, "tool", "tool_patch", focus, content={"mode": "update", "name": "run_command"})
        keys = "SELECT seq,available_seq FROM message_relation_command_events WHERE session_id='original' ORDER BY seq"
        assert stored.execute(keys).fetchall() == [(3, 5), (5, 5), (8, 8)]
        stored.execute("DELETE FROM messages WHERE session_id='original' AND seq=5")
        assert stored.execute(keys).fetchall() == [(3, 8), (8, 8)]
        verify_message_relations(stored)
        stored.rollback()
        with stored:
            stored.execute("UPDATE message_relation_command_events SET available_seq=9 WHERE seq=3")
        with pytest.raises(RuntimeRecordError, match="message_runtime_relations_unconfirmed"):
            await database.read_message_detail("original", owner, 3)
        with stored:
            stored.execute("BEGIN IMMEDIATE")
            rebuild_message_relations(stored)
        assert stored.execute(keys).fetchall() == [(3, 5), (5, 5), (8, 8)]
        assert (await database.read_message_detail("original", owner, 3)).seq == 3


@pytest.mark.parametrize(("encoding", "character", "updates"), [
    ("utf-16-le", "x", 1), ("utf-16-be", "界", 1), ("utf-32", "🔎", 3),
])
async def test_fork_copies_large_wide_tool_patches_within_the_storage_deadline(
    versioned_runtime, monkeypatch, encoding, character, updates, record_testsuite_property,
):
    installation, database, _, owner = versioned_runtime
    focus = retained_runtime_metadata({**ACP_ROOT, "connection_generation": "connection"}, tool="focus")
    body = character * (192 * 1024)
    # The two projected fields come after the body. Preserve both the raw
    # encoding and the original value when installing the branch transcript.
    raw = json.dumps({"raw_output": body, "mode": "update", "name": "run_command"}, ensure_ascii=False).encode(encoding)
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Open"})
        stored.executemany("INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
                           "VALUES('original',?,'tool','tool_patch',?,?)",
                           [(seq, raw, json.dumps(focus)) for seq in range(4, 4 + updates)])

    def storage_failed(exit_code):
        raise AssertionError(f"fork failed the storage deadline ({exit_code})") from database.health.cause

    monkeypatch.setattr(database.health, "_exit_process", storage_failed)
    started = time.perf_counter()
    await database.create_fork_session(fork_id="wide-fork", name="Fork", working_dir=str(Path(installation.db_path).parent),
        created_at="2026-12-05T00:00:00Z", parent_id="original", backend="antigravity-cli", user_id=owner,
        agent_id=None, credential_id=None, resume_id=None, fork_after_seq=3 + updates)
    record_testsuite_property("wide_patch_fork", json.dumps({"encoding": encoding, "bytes": len(raw),
        "updates": updates,
        "fork_ms": round((time.perf_counter()-started)*1_000, 3)}))
    async with database.transaction(write=False) as tx:
        assert await tx.fetch_all(
            "SELECT content FROM messages WHERE session_id='wide-fork' AND seq>=4 ORDER BY seq",
        ) == [(raw,)] * updates
        assert await tx.fetch_all(
            "SELECT seq,relation,value FROM message_runtime_relations WHERE session_id='wide-fork' "
            "AND seq>=4 AND relation IN ('command_name','patch_mode') ORDER BY seq,relation",
        ) == [(seq, relation, value) for seq in range(4, 4 + updates)
              for relation, value in [("command_name", "run_command"), ("patch_mode", "update")]]
        assert await tx.fetch_all(
            "SELECT seq,available_seq FROM message_relation_command_events WHERE session_id='wide-fork' ORDER BY seq",
        ) == [(seq, max(seq, 4)) for seq in range(3, 4 + updates)]
    await _publish_copy(database, "wide-fork", owner, 3 + updates)
    assert (await database.read_message_detail("wide-fork", owner, 3 + updates)).content.raw_output == body


@pytest.mark.parametrize("damage", ["replace key", "delete key", "missing index", "changed index"])
async def test_unconfirmed_history_projection_is_visible_and_rebuild_uses_original_rows(versioned_runtime, damage):
    from server.message_relations import (
        MESSAGE_RELATION_SCHEMA,
        rebuild_message_relations,
    )
    from server.sqlite_schema import statements

    installation, database, _, owner = versioned_runtime
    focus = retained_runtime_metadata(ACP_ROOT, tool="focus")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Open"})
        save_runtime_message(stored, 4, "tool", "tool_patch", focus, content={"mode": "update", "raw_output": False})
        if damage in {"replace key", "delete key"}:
            edit = ("UPDATE message_runtime_relations SET value='other'" if damage == "replace key"
                    else "DELETE FROM message_runtime_relations")
            stored.execute(f"{edit} WHERE session_id='original' AND seq=3 AND relation='call'")
            save_runtime_message(stored, 5, "assistant", "text", {**focus, "tool_call_id": None}, content="Later")
        else:
            stored.execute("DROP INDEX message_runtime_relations_row")
            if damage == "changed index":
                stored.execute("CREATE INDEX message_runtime_relations_row ON message_runtime_relations(seq)")
    unavailable = "message_runtime_relations_unconfirmed"
    with pytest.raises(RuntimeRecordError, match=unavailable):
        await database.load_messages("original", limit=1, max_seq=4, newest_first=True)
    with pytest.raises(RuntimeRecordError, match=unavailable):
        await database.read_message_detail("original", owner, 4)
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        with pytest.raises(RuntimeError, match="message runtime relations|complete current structure"):
            verify_main(stored)
        stored.execute("BEGIN IMMEDIATE")
        if damage in {"missing index", "changed index"}:
            stored.execute("DROP INDEX IF EXISTS message_runtime_relations_row")
            index = next(sql for sql in statements(MESSAGE_RELATION_SCHEMA)
                         if sql.lstrip().startswith("CREATE INDEX message_runtime_relations_row "))
            stored.execute(index)
        rebuild_message_relations(stored)
    assert (await database.read_message_detail("original", owner, 4)).content.raw_output is False
    assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION


@pytest.mark.parametrize("foreign_keys", [0, 1])
@pytest.mark.parametrize("replace_on", ["id", "sequence", "terminal"])
async def test_history_projection_follows_reidentified_and_replaced_messages(versioned_runtime, foreign_keys, replace_on):
    from server.message_relations import verify_message_relations

    installation, database, _, owner = versioned_runtime
    metadata = retained_runtime_metadata({**ACP_ROOT, "connection_generation": "connection"}, tool="focus")
    with closing(sqlite3.connect(installation.db_path)) as stored:
        stored.execute(f"PRAGMA foreign_keys={foreign_keys}")
        with stored:
            for seq in (3, 4):
                save_runtime_message(stored, seq, "tool", "tool_patch", metadata,
                                      content={"mode": "snapshot", "name": "run_command"},
                                      terminal="old-request" if seq == 4 and replace_on == "terminal" else None)
        with pytest.raises(RuntimeRecordError, match="invalid_runtime_record"):
            await database.read_message_detail("original", owner, 3)

        stored.execute("UPDATE messages SET rowid=1000 WHERE session_id='original' AND seq=4")
        verify_message_relations(stored)
        stored.rollback()
        verify_message_relations(stored)
        with stored:
            stored.execute("UPDATE messages SET _rowid_=1000 WHERE session_id='original' AND seq=4")
        verify_message_relations(stored)
        with pytest.raises(RuntimeRecordError, match="invalid_runtime_record"):
            await database.read_message_detail("original", owner, 3)

        replace = ("INSERT OR REPLACE INTO messages(id,session_id,seq,role,type,content,terminal_request_id) "
                   "VALUES(?,'original',?,'assistant','text','\"Replacement\"',?)")
        parameters = (1000 if replace_on == "id" else None, 4 if replace_on == "sequence" else 5,
                      "old-request" if replace_on == "terminal" else None)
        stored.execute(replace, parameters)
        verify_message_relations(stored)
        stored.rollback()
        verify_message_relations(stored)
        with pytest.raises(RuntimeRecordError, match="invalid_runtime_record"):
            await database.read_message_detail("original", owner, 3)
        with stored:
            stored.execute(replace, parameters)
        verify_message_relations(stored)
        assert (await database.read_message_detail("original", owner, 3)).seq == 3
