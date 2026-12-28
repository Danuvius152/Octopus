"""Publication verifies current storage and recovered copies without repairing them."""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from server.database import Database
from server.db.schema import CURRENT_VERSION
from server.routers.sessions import get_session
from server.runtime_record_reads import (
    RuntimeRecordError,
)
from server.session_manager import SessionManager
from server.storage_verification import verify_main, verify_storage
from tests.accounts import create_account
from tests.storage_publication_support import admit_periodic_schedule
from tests.storage_publication_support import installation as installation


@pytest.mark.parametrize("module", [
    "server.runtime_record_reads", "server.browser_messages", "server.message_relations",
    "server.storage_verification", "server.db.sessions", "server.portability",
])
def test_history_import_does_not_register_live_backends(module):
    program = """
import importlib
import sys

importlib.import_module(sys.argv[1])
assert "server.harness" not in sys.modules, sys.argv[1]
"""
    result = subprocess.run([sys.executable, "-c", program, module], cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize('damage', ['missing-index', 'missing-active-session-index', 'retained-index', 'extra-column', 'unknown-trigger',
                                   'quoted-primary', 'quoted-default', 'missing-unique', 'retired-input', 'nested-retired-input'])
async def test_publication_rejects_incompatible_current_structure_or_facts_without_repair(installation, damage):
    path = Path(installation.db_path)
    with sqlite3.connect(path) as db:
        if damage == 'missing-index':
            db.execute('DROP INDEX messages_unique_sequence')
        elif damage == 'missing-active-session-index':
            db.execute('DROP INDEX idx_sessions_active_agent')
        elif damage == 'retained-index':
            db.execute('CREATE INDEX idx_messages_session ON messages(session_id, seq)')
        elif damage == 'extra-column':
            db.execute('ALTER TABLE agents ADD COLUMN unknown_configuration TEXT')
        elif damage == 'unknown-trigger':
            db.execute('CREATE TRIGGER unknown_effect AFTER INSERT ON agents BEGIN DELETE FROM messages; END')
        elif damage == 'retired-input':
            db.execute("UPDATE client_submissions SET payload='{\"wiki_mode\":\"off\"}'")
        elif damage == 'nested-retired-input':
            db.execute("UPDATE client_submissions SET payload='{\"operation\":{\"kind\":\"message\",\"wiki_mode\":\"off\"}}'")
        else:
            table = {'quoted-primary': 'agents', 'quoted-default': 'backend_credentials', 'missing-unique': 'users'}[damage]
            original = db.execute('SELECT sql FROM sqlite_schema WHERE name=?', (table,)).fetchone()[0]
            replacements = {
                'quoted-primary': ('id TEXT PRIMARY KEY', 'id TEXT "PRIMARY" "KEY"'),
                'quoted-default': ("DEFAULT 'active'", '''DEFAULT "'active'"'''),
                'missing-unique': ('username TEXT NOT NULL UNIQUE COLLATE NOCASE', 'username TEXT NOT NULL COLLATE NOCASE'),
            }
            changed = original.replace(*replacements[damage])
            assert changed != original
            rows = db.execute(f'SELECT * FROM {table}').fetchall()
            dependents = [row[0] for row in db.execute(
                "SELECT sql FROM sqlite_schema WHERE tbl_name=? AND type IN ('index','trigger') AND sql IS NOT NULL", (table,))]
            db.execute(f'DROP TABLE {table}')
            db.execute(changed)
            for declaration in dependents:
                db.execute(declaration)
            for row in rows:
                db.execute(f'INSERT INTO {table} VALUES({",".join("?" for _ in row)})', row)
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match='current'):
        verify_storage(installation)
    assert path.read_bytes() == before


async def test_publication_verification_leaves_current_messages_and_input_facts_unchanged(installation):
    path = Path(installation.db_path)
    before = path.read_bytes()
    assert verify_storage(installation)['main_format_version'] == CURRENT_VERSION
    assert path.read_bytes() == before
    database = Database(str(path))
    await database.initialize()
    try:
        assert (await database.load_messages('original'))[0]['content'] == 'Original input 原文'
        submission = await database.get_client_submission('original', 'input')
        assert submission['payload'] == {'operation': {'kind': 'message', 'content': 'Retained input',
                                                     'attachment_ids': [], 'wiki_mode': 'read'}}
        assert submission['request_id'] == 'original-request'
    finally:
        await database.close()


@pytest.mark.parametrize("revision", [None, "a" * 64, "damaged"])
def test_publication_validates_declared_conversation_handoff_bindings(installation, revision):
    path = Path(installation.db_path)
    metadata: dict[str, object] = {"prefilled_prompt": "saved"}
    if revision is not None:
        metadata["handoff_source"] = {"session_id": "other-source", "revision": revision}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE sessions SET fork_metadata=? WHERE id='original'", (json.dumps(metadata),))
        if revision == "damaged":
            with pytest.raises(RuntimeError, match="invalid conversation handoff binding"):
                verify_main(db)
        else:
            assert verify_main(db) == CURRENT_VERSION


def test_publication_requires_a_closed_handoff_admission_to_have_no_execution(installation):
    with closing(sqlite3.connect(installation.db_path)) as db, db:
        db.execute("INSERT INTO client_submissions (session_id,client_id,payload_sha256,request_id,receipt,execution_state,reason_code) "
                   "VALUES ('original','sealed','','sealed-id',?,'withdrawn','handoff_admission_closed')",
                   (json.dumps({"accepted": False, "code": "handoff_admission_closed"}),))
        assert verify_main(db) == CURRENT_VERSION
        db.execute("UPDATE client_submissions SET execution_owner='sealed-id' WHERE client_id='sealed'")
        with pytest.raises(RuntimeError, match="invalid closed handoff admission"):
            verify_main(db)


def test_publication_checks_legacy_schedule_evidence_without_inventing_a_completion(installation):
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("""INSERT INTO schedules (id,name,prompt,created_at,last_fired_at,last_run_session_id,last_run_outcome)
            VALUES ('legacy','Legacy schedule','report','created','2026-01-01T07:00:00Z','original','legacy/unknown')""")
    assert verify_storage(installation)['main_format_version'] == CURRENT_VERSION

    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE schedules SET last_completed_at='2026-01-01T07:20:00Z' WHERE id='legacy'")
    with pytest.raises(RuntimeError, match='schedule.*snapshot'):
        verify_storage(installation)


@pytest.mark.parametrize('damage', ['missing receipt', 'wrong delivery', 'wrong agent', 'wrong account'])
async def test_publication_checks_active_schedule_against_its_original_admission(installation, tmp_path, damage):
    database = Database(installation.db_path)
    await database.initialize()
    try:
        await admit_periodic_schedule(database, tmp_path)
        owner, = await database.list_users()
        await database.save_agent(agent_id="aaaa00000001", name="Another Agent", created_at="created",
                                  updated_at="created", user_id=owner["id"])
        second, _ = await create_account(database, username="another-owner")
    finally:
        await database.close()
    assert verify_storage(installation)['main_format_version'] == CURRENT_VERSION

    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        if damage == 'missing receipt':
            stored.execute("DELETE FROM client_submissions WHERE session_id='schedule-carrier'")
        elif damage == 'wrong delivery':
            stored.execute("UPDATE client_submissions SET payload=json_set(payload,'$.delivery_id','schedule:other:periodic:fire') "
                           "WHERE session_id='schedule-carrier'")
        elif damage == 'wrong agent':
            stored.execute("UPDATE sessions SET agent_id='aaaa00000001' WHERE id='schedule-carrier'")
        elif damage == 'wrong account':
            stored.execute("UPDATE sessions SET user_id=? WHERE id='schedule-carrier'", (second["id"],))
    with pytest.raises(RuntimeError, match='active schedule fire without its original admission'):
        verify_storage(installation)


async def test_history_and_publication_read_saved_runtime_sources(installation):
    legacy = {
        "request_id": "old-request", "attempt_id": "old-attempt", "tool_call_id": "spawn",
        "native": {"thread_id": "codex-child", "turn_id": "child-turn", "item_id": "child-item",
                   "root_thread_id": "codex-root", "root_turn_id": "root-turn",
                   "parent_thread_id": "codex-root", "phase": "commentary"},
    }
    legacy_card = {"task_id": "codex-child", "card_id": "legacy-card",
                   "native_thread_id": "codex-child", "native_turn_id": "child-turn",
                   "tool_call_id": "spawn", "status": "interrupted", "stop_reason": "user_stop"}
    acp = {
        "version": 1,
        "source": {"kind": "acp", "session_id": "agy-root", "root_session_id": "agy-root"},
    }
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        owner, = stored.execute("SELECT user_id FROM sessions WHERE id='original'").fetchone()
        stored.execute("UPDATE sessions SET backend='codex', archived=1 WHERE id='original'")
        stored.execute("INSERT INTO sessions(id,name,working_dir,created_at,backend,archived,user_id) "
                       "SELECT 'agd','Saved AGY',working_dir,created_at,'antigravity-cli',1,user_id "
                       "FROM sessions WHERE id='original'")
        stored.executemany(
            "INSERT INTO messages(session_id,seq,role,type,content,tool_input,runtime_metadata) "
            "VALUES(?,?,?,?,?,?,?)",
            [
                ("original", 3, "system", "native_subagent", None, json.dumps(legacy_card), json.dumps(legacy)),
                ("agd", 1, "assistant", "text", '"Saved root text"', None, json.dumps({
                    "request_id": "agy-request", "attempt_id": "agy-attempt", "record": acp,
                })),
            ],
        )

    database = Database(installation.db_path)
    await database.initialize()
    manager = SessionManager()
    await manager.initialize(database)
    try:
        old = await get_session(manager, "original", user_id=owner, view="full")
        saved = old.messages[-1].model_dump()
        assert saved["runtime_metadata"] == {**legacy, "receipt": None}
        assert saved["tool_input"] == legacy_card
        new = await get_session(manager, "agd", user_id=owner, view="full")
        saved = new.messages[-1].model_dump()
        assert saved["content"] == "Saved root text"
        assert saved["runtime_metadata"]["record"] == acp
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
    finally:
        await database.close()


@pytest.mark.parametrize("damage", ["foreign-backend", "synthetic-agy-turn"])
async def test_publication_rejects_invalid_runtime_source(installation, damage):
    source = {"kind": "acp", "session_id": "agy-root", "root_session_id": "agy-root"}
    backend = "codex" if damage == "foreign-backend" else "antigravity-cli"
    if damage == "synthetic-agy-turn":
        source["turn_id"] = "invented-turn"
    raw = json.dumps({
        "request_id": "request", "attempt_id": "attempt", "record": {"version": 1, "source": source},
    })
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend=? WHERE id='original'", (backend,))
        stored.execute("INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
                       "VALUES('original',3,'assistant','text','\"Saved text\"',?)", (raw,))
    before = Path(installation.db_path).read_bytes()
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)
    assert Path(installation.db_path).read_bytes() == before
    database = Database(installation.db_path)
    await database.initialize()
    try:
        with pytest.raises(RuntimeRecordError, match="invalid_runtime_record"):
            await database.load_messages("original")
    finally:
        await database.close()


@pytest.mark.parametrize("field", ["backend", "origin"])
@pytest.mark.parametrize("raw", ["", "unsupported", sqlite3.Binary(b"codex")])
async def test_publication_rejects_invalid_original_session_field(installation, field, raw):
    path = Path(installation.db_path)
    with closing(sqlite3.connect(path)) as stored, stored:
        stored.execute(f"UPDATE sessions SET {field}=? WHERE id='original'", (raw,))
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match=f"Session original: invalid {field}"):
        verify_storage(installation)
    assert path.read_bytes() == before


async def test_publication_checks_configuration_in_committed_wal(installation):
    path = Path(installation.db_path)
    with closing(sqlite3.connect(path)) as stored:
        assert stored.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        stored.execute("PRAGMA wal_autocheckpoint=0")
        before = path.read_bytes()
        with stored:
            agent_id, = stored.execute("SELECT id FROM agents").fetchone()
            stored.execute("UPDATE agents SET backend='invalid' WHERE id=?", (agent_id,))
        assert path.read_bytes() == before
        with pytest.raises(RuntimeError, match=f"Agent {agent_id}: invalid configuration field backend"):
            verify_storage(installation)
        assert path.read_bytes() == before


async def test_restored_copy_must_pass_offline_verification_after_in_place_agent_repair(installation, tmp_path):
    source = Path(installation.db_path)
    backup = tmp_path / "restore-target" / "main.db"
    backup.parent.mkdir()
    with closing(sqlite3.connect(source)) as stored, closing(sqlite3.connect(backup)) as copied:
        agent_id, = stored.execute("SELECT id FROM agents").fetchone()
        with stored:
            stored.execute("UPDATE agents SET subagents='null' WHERE id=?", (agent_id,))
            stored.execute("UPDATE sessions SET agent_id=?, backend='codex', origin='application'", (agent_id,))
        stored.backup(copied)
    restored = installation.model_copy(update={"db_path": str(backup)})
    before = backup.read_bytes()
    with pytest.raises(RuntimeError, match=f"Agent {agent_id}: invalid configuration field subagents"):
        verify_storage(restored)
    assert backup.read_bytes() == before

    with closing(sqlite3.connect(backup)) as copied, copied:
        copied.execute("UPDATE agents SET subagents='[]' WHERE id=?", (agent_id,))

    assert verify_storage(restored)["main_format_version"] == CURRENT_VERSION
    with closing(sqlite3.connect(backup)) as copied:
        assert copied.execute("SELECT id, subagents FROM agents").fetchall() == [(agent_id, "[]")]
        assert copied.execute("SELECT id, agent_id FROM sessions").fetchall() == [("original", agent_id)]
    with pytest.raises(RuntimeError, match=f"Agent {agent_id}: invalid configuration field subagents"):
        verify_storage(installation)


@pytest.mark.parametrize('raw', ['{}', '{"version":true,"paths":[]}', '{"version":2,"paths":[]}',
                                '{"version":1,"paths":["../outside"]}', '{"version":1,"paths":["a","a"]}',
                                '{"version":1,"paths":["unfinished"', '{"version":1,"paths":["' + 'x' * 262144 + '"]}'])
async def test_publication_refuses_incomplete_or_invalid_ignored_baseline(installation, raw):
    path = Path(installation.db_path)
    with closing(sqlite3.connect(path)) as stored, stored:
        stored.execute('UPDATE messages SET git_ignored_baseline=?', (raw,))
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match='ignored-path baseline'):
        verify_storage(installation)
    assert path.read_bytes() == before


async def test_publication_uses_the_same_main_database_alias_as_current_startup(installation, tmp_path):
    original = Path(installation.db_path)
    alias = tmp_path / 'main-alias.db'
    alias.symlink_to(original)
    installation.db_path = str(alias)
    before = original.read_bytes()
    assert verify_storage(installation)['main_format_version'] == CURRENT_VERSION
    assert original.read_bytes() == before


@pytest.mark.parametrize('external_id', [None, 'octocat:123', '01', '1\x00tail'])
async def test_current_verifier_rejects_invalid_github_facts_even_if_constraints_were_bypassed(installation, external_id):
    with sqlite3.connect(installation.db_path) as db:
        db.execute('PRAGMA ignore_check_constraints=ON')
        db.execute('INSERT INTO connector_installations(id,kind,label,auth_type,external_account_id,created_at) '
                   'VALUES(?,?,?,?,?,?)', ('bad-github', 'github', 'Original label', 'oauth', external_id, 'time'))
        with pytest.raises(RuntimeError, match='GitHub identity'):
            verify_main(db)


@pytest.mark.parametrize('damage', ['unknown-disposition', 'missing-error', 'invalid-error-type'])
async def test_publication_rejects_invalid_current_return_diagnostics_without_repair(installation, damage):
    snapshot = {
        'work_id': 'original-work', 'parent_work_id': None, 'target_agent_name': 'Worker',
        'request': 'Retained request', 'created_at': 'time', 'state': 'completed', 'finished_at': 'later',
        'error': None, 'awaiting_sub_relay': False, 'deferred_request_id': None,
        'terminal_disposition': 'unknown', 'terminal_delivery_error': 'Original ACK lost',
        'knowledge_context': None,
    }
    if damage == 'unknown-disposition':
        snapshot['terminal_disposition'] = 'replay_forever'
    elif damage == 'missing-error':
        del snapshot['terminal_delivery_error']
    else:
        snapshot['terminal_delivery_error'] = []
    path = Path(installation.db_path)
    with sqlite3.connect(path) as db:
        db.execute('UPDATE sessions SET delegation_state=? WHERE id=?', (json.dumps(snapshot), 'original'))
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match='invalid current delegation snapshot'):
        verify_storage(installation)
    assert path.read_bytes() == before


@pytest.mark.parametrize('damage', ['missing-root', 'wrong-input', 'repeated-attempt'])
async def test_publication_checks_native_input_correlations_without_backfilling(installation, damage):
    evidence = {'attempt_id': 'attempt-1', 'input_id': 'original-request', 'state': 'accepted',
                'rpc_id': 'rpc-1', 'thread_id': 'thread-1', 'turn_id': 'turn-1', 'acceptance_source': 'start_response'}
    if damage == 'missing-root':
        evidence.pop('turn_id')
    elif damage == 'wrong-input':
        evidence['input_id'] = 'another-request'
    entries = [evidence, evidence] if damage == 'repeated-attempt' else [evidence]
    path = Path(installation.db_path)
    with sqlite3.connect(path) as db:
        db.execute('UPDATE client_submissions SET native_inputs=?', (json.dumps(entries),))
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match='invalid current native input evidence'):
        verify_storage(installation)
    assert path.read_bytes() == before


@pytest.mark.parametrize("damage", ["duplicate-rpc", "detached-response"])
async def test_publication_checks_acp_managed_return_bindings_without_exit_evidence(installation, damage):
    path = Path(installation.db_path)
    group = {"transport": "antigravity-acp", "attempt_id": "attempt", "connection_generation": "connection",
             "thread_id": "root"}
    opening = {**group, "input_id": "original-request", "state": "unknown", "rpc_id": "opening"}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE sessions SET backend='antigravity-cli'")
        db.execute("UPDATE client_submissions SET native_inputs=?,delivery_state='unknown'", (json.dumps([opening]),))
        for slot, task in enumerate(("first", "second"), start=1):
            delivery_id = f"bg:{task}"
            payload = {"operation": {"kind": "message", "content": "Background result", "attachment_ids": []},
                       "source": "bg", "delivery_id": delivery_id, "return_attempt_id": "attempt"}
            proof = {**group, "kind": "steer", "input_id": task, "owner_request_id": "original-request",
                     "state": "rejected", "rpc_id": task, "write_order": slot}
            db.execute("""INSERT INTO client_submissions
                          (session_id,client_id,payload_sha256,request_id,payload,execution_state,execution_owner,native_inputs)
                          VALUES ('original',?,'digest',?,?,'pending',?,?)""",
                       (f"bg:{delivery_id}", task, json.dumps(payload),
                        "original-request" if slot == 1 else None, json.dumps([proof])))
    assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
    with closing(sqlite3.connect(path)) as db, db:
        if damage == "duplicate-rpc":
            db.execute("""UPDATE client_submissions SET execution_owner='original-request',
                         native_inputs=json_set(native_inputs,'$[0].rpc_id','first') WHERE request_id='second'""")
        else:
            db.execute("""UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].response_error_code',-32601)
                         WHERE request_id='second'""")
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="invalid current native input evidence"):
        verify_storage(installation)
    assert path.read_bytes() == before


@pytest.mark.parametrize(("damage", "diagnostic"), [
    ("credential-row", "credential for an invalid or host-login backend"),
    ("agent-binding", "binding for a host-login backend in agents"),
    ("session-binding", "binding for a host-login backend in sessions"),
    ("acp-in-claude", "invalid current native input evidence"),
    ("codex-in-acp", "invalid current native input evidence"),
])
def test_publication_checks_native_transport_and_host_login_ownership(installation, damage, diagnostic):
    path = Path(installation.db_path)
    with closing(sqlite3.connect(path)) as stored, stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
        if damage in {"acp-in-claude", "codex-in-acp"}:
            evidence = {"attempt_id": "attempt", "input_id": "original-request"}
            if damage == "acp-in-claude":
                evidence["transport"] = "antigravity-acp"
            else:
                stored.execute("UPDATE sessions SET backend='antigravity-cli'")
            stored.execute("UPDATE client_submissions SET native_inputs=?", (json.dumps([evidence]),))
        else:
            backend = "antigravity-cli" if damage == "credential-row" else "codex"
            stored.execute("""INSERT INTO backend_credentials(user_id,id,backend,label,auth_type,created_at)
                                VALUES(?,'fixture',?,'Fixture','oauth','time')""", (owner, backend))
            if damage == "agent-binding":
                stored.execute("UPDATE agents SET backend='antigravity-cli',credential_id='fixture'")
            elif damage == "session-binding":
                stored.execute("UPDATE sessions SET backend='antigravity-cli',credential_id='fixture'")
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match=diagnostic):
        verify_storage(installation)
    assert path.read_bytes() == before


@pytest.mark.parametrize('progress_ids', [None, 'input', {'id': 'input'}, [''], ['input', 1], ['input', 'input']])
async def test_publication_rejects_malformed_handoff_progress_ids(installation, progress_ids):
    path = Path(installation.db_path)
    payload = {
        'source': 'handoff', 'operation': {'kind': 'message', 'content': 'Next ticket', 'attachment_ids': []},
        'handoff_backend': 'codex', 'delivery_id': 'handoff-id', 'handoff_from': 'parent',
        'previous_native_id': 'native-parent', 'knowledge': '{}', 'trusted_request': 'Original batch',
        'answered_progress_request_ids': progress_ids,
    }
    with sqlite3.connect(path) as db:
        db.execute('UPDATE client_submissions SET payload=?', (json.dumps(payload),))
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match='invalid current native input evidence'):
        verify_storage(installation)
    assert path.read_bytes() == before
