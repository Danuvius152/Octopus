"""Publication checks current declarations and facts without changing storage."""

import json
import sqlite3
import time
import zipfile
from contextlib import closing, contextmanager
from pathlib import Path

import pytest

from server.config import settings
from server.crypto import master_key
from server.database import Database
from server.db.portability import snapshot_account
from server.db.schedules import ScheduleAdmission, ScheduleFire
from server.db.schema import CURRENT_VERSION
from server.models import MessageExportPage
from server.portability import export_account, import_account
from server.routers.sessions import get_session
from server.runtime_record_reads import (
    RuntimeRecordError,
    RuntimeRecordReadBudgetExceeded,
)
from server.service_installation import InstallationError, configure_service
from server.session_manager import SessionManager
from server.session_operations import source_submission_client_id
from server.storage_verification import verify_main, verify_storage
from tests.accounts import create_account
from tests.test_service_runtime import installation_settings


@pytest.fixture
async def installation(tmp_path, monkeypatch):
    config, _ = installation_settings(tmp_path / 'installation')
    for name, value in config.model_dump().items():
        monkeypatch.setattr(settings, name, value)
    database = Database(config.db_path)
    await database.initialize()
    owner, _ = await create_account(database)
    await database.save_session('original', 'Saved session', str(tmp_path), 'time', user_id=owner['id'])
    await database.append_message('original', 2, 'user', 'text', 'Original input 原文')
    await database.admit_client_submission('original', 'input', 'digest', 'original-request',
                                            payload={'content': 'Retained input', 'attachment_ids': [], 'wiki_mode': 'read'}, receipt={'accepted': True})
    await database.close()
    return config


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


def test_publication_checks_legacy_schedule_evidence_without_inventing_a_completion(installation):
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("""INSERT INTO schedules (id,name,prompt,created_at,last_fired_at,last_run_session_id,last_run_outcome)
            VALUES ('legacy','Legacy schedule','report','created','2026-01-01T07:00:00Z','original','legacy/unknown')""")
    assert verify_storage(installation)['main_format_version'] == CURRENT_VERSION

    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE schedules SET last_completed_at='2026-01-01T07:20:00Z' WHERE id='legacy'")
    with pytest.raises(RuntimeError, match='schedule.*snapshot'):
        verify_storage(installation)


async def _admit_periodic_schedule(database, working_dir):
    owner, = await database.list_users()
    agent = await database.get_system_agent(owner["id"])
    await database.save_session("schedule-carrier", "Scheduled session", str(working_dir), "created",
                                agent_id=agent["id"], user_id=owner["id"])
    await database.save_schedule("plan", agent["id"], "Plan", "report", "created", interval_seconds=3600,
                                 origin_session_id="schedule-carrier")
    definition = await database.get_schedule_definition("plan")
    fire = ScheduleFire.periodic("plan", "2026-01-01T07:00:00Z")
    created, _ = await database.admit_client_submission(
        "schedule-carrier", source_submission_client_id("schedule", fire.delivery_id), "digest", fire.request_id,
        payload={"source": "schedule", "delivery_id": fire.delivery_id, "content": "report", "attachment_ids": []},
        receipt={"accepted": True}, schedule=ScheduleAdmission(fire, definition, lambda: None),
    )
    assert created
    return fire


@pytest.mark.parametrize('damage', ['missing receipt', 'wrong delivery', 'wrong agent', 'wrong account'])
async def test_publication_checks_active_schedule_against_its_original_admission(installation, tmp_path, damage):
    database = Database(installation.db_path)
    await database.initialize()
    try:
        await _admit_periodic_schedule(database, tmp_path)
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


_ACP_ROOT = {"kind": "acp", "session_id": "root", "root_session_id": "root", "input_group_id": "group"}


def _retained_runtime_metadata(source, *, attempt="attempt", tool=None, **evidence):
    return {"request_id": "request", "attempt_id": attempt, "tool_call_id": tool,
            "record": {"version": 1, "source": source, **evidence}}


def _save_runtime_message(stored, seq, role, kind, metadata, *, content=None, inputs=None, terminal=None):
    stored.execute(
        "INSERT INTO messages(session_id,seq,role,type,content,tool_input,runtime_metadata,terminal_request_id) "
        "VALUES('original',?,?,?,?,?,?,?)", (seq, role, kind, json.dumps(content),
        json.dumps(inputs) if inputs is not None else None, json.dumps(metadata), terminal),
    )


@pytest.fixture
async def versioned_runtime(installation):
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        owner, = stored.execute("SELECT user_id FROM sessions WHERE id='original'").fetchone()
        stored.execute("UPDATE sessions SET backend='antigravity-cli', archived=1 WHERE id='original'")
    database = Database(installation.db_path)
    await database.initialize()
    manager = SessionManager()
    await manager.initialize(database)
    try:
        yield installation, database, manager, owner
    finally:
        await database.close()


@pytest.mark.parametrize("damage", [None, "cross-attempt-parent", "wrong-native-parent", "reassigned-card",
                                    "foreign-trigger", "parent-is-text"])
async def test_saved_work_observations_keep_card_scope_and_coverage(versioned_runtime, damage):
    installation, _, manager, owner = versioned_runtime
    parent = {"card_id": "parent", "trigger_tool_call_id": "spawn"}
    child = {"card_id": "child", "parent_card_id": "parent", "trigger_tool_call_id": "nested-spawn"}
    another = child | {"card_id": "next-card"}
    parent_source = _ACP_ROOT | {"session_id": "native-parent"}
    child_source = _ACP_ROOT | {"session_id": "native-child", "parent_session_id": "native-parent"}
    if damage == "wrong-native-parent":
        child_source["parent_session_id"] = "wrong-parent"
    observer = {"status": "interrupted", "stop_reason": "user_stop", "observation_status": "closed",
                "coverage": "partial", "close_reason": "stop", "last_activity_at": "2026-12-02T03:55:00Z",
                "truncated": True}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        attempt = "foreign-attempt" if damage == "cross-attempt-parent" else "attempt"
        _save_runtime_message(stored, 3, "assistant", "tool_use", _retained_runtime_metadata(
            _ACP_ROOT, attempt="foreign-attempt" if damage == "foreign-trigger" else attempt, tool="spawn"))
        fake_parent = damage == "parent-is-text"
        _save_runtime_message(stored, 4, "assistant" if fake_parent else "system",
                              "text" if fake_parent else "native_subagent", _retained_runtime_metadata(
                                  parent_source, attempt=attempt, work=parent))
        _save_runtime_message(stored, 5, "assistant", "tool_use", _retained_runtime_metadata(
            parent_source, attempt=attempt, tool="nested-spawn", work=parent))
        _save_runtime_message(stored, 6, "system", "native_subagent", _retained_runtime_metadata(_ACP_ROOT, work=child))
        _save_runtime_message(stored, 7, "system", "native_subagent", _retained_runtime_metadata(child_source, work=another))
        _save_runtime_message(stored, 8, "system", "native_subagent", _retained_runtime_metadata(child_source, work=child, observation=observer))
        _save_runtime_message(stored, 9, "assistant", "text", _retained_runtime_metadata(
            child_source | {"session_id": "wrong-child"} if damage == "reassigned-card" else child_source,
            work=child if damage == "reassigned-card" else another), content="Known child body")
    if damage is not None:
        with pytest.raises(RuntimeRecordError):
            await get_session(manager, "original", user_id=owner, view="full")
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
        return
    detail = await get_session(manager, "original", user_id=owner, view="full")
    assert detail.messages[-2].model_dump()["runtime_metadata"]["record"]["observation"] == observer
    assert detail.messages[-1].model_dump()["runtime_metadata"]["record"]["work"] == another
    assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION


@pytest.mark.parametrize("damage", [None, "orphan-update", "foreign-call-scope", "duplicate-snapshot",
                                     "duplicate-use", "duplicate-opening", "duplicate-result", "incomplete-snapshot"])
async def test_saved_tool_patch_has_one_complete_body_and_original_call(versioned_runtime, damage):
    installation, database, manager, owner = versioned_runtime
    metadata = _retained_runtime_metadata(_ACP_ROOT, tool="tool")
    snapshot = {"mode": "snapshot", "name": "Run", "raw_input": False, "raw_output": 0, "content": ["first"]}
    update = {"mode": "update", "name": None, "raw_output": "", "content": []}
    large = {"mode": "update", "raw_input": "x" * 25_000}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        if damage != "orphan-update":
            if damage == "incomplete-snapshot":
                snapshot.pop("name")
            if damage == "duplicate-opening":
                _save_runtime_message(stored, 3, "assistant", "tool_use", metadata)
            else:
                _save_runtime_message(stored, 3, "tool", "tool_patch", metadata, content=snapshot)
        if damage == "foreign-call-scope":
            metadata = _retained_runtime_metadata(_ACP_ROOT | {"input_group_id": "other"}, tool="tool")
        if damage == "duplicate-snapshot":
            update = snapshot
        _save_runtime_message(stored, 4, "tool", "tool_patch", metadata, content=update)
        _save_runtime_message(stored, 5, "tool", "tool_patch", metadata, content=large)
        if damage in {"duplicate-use", "duplicate-opening"}:
            _save_runtime_message(stored, 6, "assistant", "tool_use", metadata)
        elif damage == "duplicate-result":
            _save_runtime_message(stored, 6, "tool", "tool_result", metadata)
            _save_runtime_message(stored, 7, "tool", "tool_result", metadata)
    if damage is not None:
        with pytest.raises(RuntimeRecordError):
            await get_session(manager, "original", user_id=owner, view="full")
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 4)
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
        return
    view = await get_session(manager, "original", user_id=owner, view="full")
    assert [row.model_dump()["content"] for row in view.messages[-3:]] == [snapshot, update, large]
    browser = await get_session(manager, "original", user_id=owner, view="browser")
    preview = browser.messages[-1].model_dump()
    assert preview["body_state"] == "preview"
    assert preview["runtime_metadata"]["tool_call_id"] == "tool"
    assert preview["detail_ref"] == "/api/sessions/original/messages/5"
    row = await database.read_message_detail("original", owner, 5)
    assert row.model_dump()["content"] == large
    export = await database.read_message_export("original", owner)
    assert MessageExportPage.model_validate_json(export.model_dump_json()).messages[-2].model_dump()["content"] == update
    assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION


@pytest.mark.parametrize("case", ["valid", "empty", "missing-seqs", "wrong-owner", "wrong-root", "wrong-group",
                                  "wrong-attempt", "child", "progress", "missing-body", "duplicate", "future",
                                  "implicit-terminal", "no-answer", "missing-group", "empty-missing-group",
                                  "duplicate-reference-key", "nonfinite-reference", "deep-reference"])
async def test_saved_final_reference_uses_original_terminal_and_body(versioned_runtime, case):
    installation, database, manager, owner = versioned_runtime
    body_source = {"child": _ACP_ROOT | {"session_id": "child"},
                   "wrong-group": _ACP_ROOT | {"input_group_id": "another"}}.get(case, _ACP_ROOT)
    ref_source = (_ACP_ROOT | {"session_id": "unproven", "root_session_id": "unproven"}
                  if case == "wrong-root" else _ACP_ROOT)
    terminal_source = _ACP_ROOT
    if case in {"missing-group", "empty-missing-group"}:
        ref_source = body_source = terminal_source = {"kind": "acp", "session_id": "root", "root_session_id": "root"}
    seqs = {"empty": [], "empty-missing-group": [], "wrong-root": [], "missing-body": [4], "duplicate": [3, 3], "future": [7],
            "implicit-terminal": [7]}.get(case, [3])
    answer = {"version": 1, "source": ref_source, "attempt_id": "attempt", "message_seqs": seqs}
    if case == "missing-seqs":
        del answer["message_seqs"]
    outcome = {"kind": "outcome", "status": "success", "request_id": "request", "final_answer": answer}
    if case == "implicit-terminal":
        del outcome["kind"]
        ref_source = body_source = _ACP_ROOT | {"session_id": "foreign-root", "root_session_id": "foreign-root"}
        answer["source"] = ref_source
    if case == "no-answer":
        del outcome["final_answer"]
    context = {"request_id": "foreign" if case == "wrong-owner" else "request", "attempt_id": "attempt"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        purpose = "progress" if case in {"child", "progress", "no-answer"} else "final_answer"
        _save_runtime_message(stored, 7 if case == "implicit-terminal" else 3, "assistant", "text", _retained_runtime_metadata(
            body_source, attempt="foreign" if case == "wrong-attempt" else "attempt", text_purpose=purpose),
            content="Original body", inputs={"attempt_context": context})
        _save_runtime_message(stored, 6, "system", "result", _retained_runtime_metadata(terminal_source),
                              content=outcome, inputs={"attempt_context": context}, terminal="request")
        invalid_selection = {"duplicate-reference-key": '"message_seqs": [], "message_seqs": [3]',
                             "nonfinite-reference": '"message_seqs": [1e999]',
                             "deep-reference": '"message_seqs": ' + "[" * 990 + "3" + "]" * 990}.get(case)
        if invalid_selection is not None:
            raw = json.dumps(outcome).replace('"message_seqs": [3]', invalid_selection)
            stored.execute("UPDATE messages SET content=? WHERE session_id='original' AND seq=6", (raw,))
    result = await database.read_session_result("original", "request")
    if invalid_selection is not None:
        assert result.outcome is not None and result.outcome.status == "success"
    if case == "no-answer":
        assert result.missing == "answer_reference_missing" and result.fragments == ()
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
        return
    if case not in {"valid", "empty"}:
        assert result.missing in {"answer_reference_invalid", "terminal_invalid"}
        assert result.fragments == ()
        with pytest.raises(RuntimeRecordError):
            await get_session(manager, "original", user_id=owner, view="full")
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
        return
    assert result.missing is None
    assert result.fragments == (("Original body",) if case == "valid" else ())
    detail = await get_session(manager, "original", user_id=owner, view="full")
    assert detail.messages[-1].model_dump()["content"]["final_answer"] == answer
    assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION


@pytest.mark.parametrize(("role", "kind", "body"), [
    ("tool", "tool_patch", {"mode": "snapshot", "name": "Original"}),
    ("system", "native_compaction", {"mode": "update", "compaction_id": "observed", "during_resume": False, "status": "completed"}),
])
async def test_retained_patch_requires_its_versioned_source_at_every_boundary(versioned_runtime, role, kind, body):
    installation, database, manager, owner = versioned_runtime
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, role, kind, None, content=body)
    with pytest.raises(RuntimeRecordError):
        await get_session(manager, "original", user_id=owner, view="full")
    with pytest.raises(RuntimeRecordError):
        await database.read_message_export("original", owner)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


async def test_export_codec_rejects_damaged_versioned_tool_patch(versioned_runtime):
    from pydantic import ValidationError

    _, database, _, owner = versioned_runtime
    page = (await database.read_message_export("original", owner)).model_dump()
    assert MessageExportPage.model_validate(page).messages[0].type == "text"
    page["messages"].append({"role": "tool", "type": "tool_patch", "content": {"mode": "snapshot"},
                             "runtime_metadata": _retained_runtime_metadata(_ACP_ROOT, tool="tool")})
    with pytest.raises(ValidationError):
        MessageExportPage.model_validate(page)


async def test_openapi_accepts_an_export_with_patch_and_legacy_rows(versioned_runtime):
    from jsonschema import Draft202012Validator
    from pydantic import TypeAdapter, ValidationError

    from server.main import app
    from server.models import MessageRead

    installation, database, _, owner = versioned_runtime
    fixture = Path(__file__).parent / "fixtures" / "legacy-message-extension.json"
    opaque_legacy = json.loads(fixture.read_text(encoding="utf-8"))
    await database.append_message("original", 3, opaque_legacy["role"], opaque_legacy["type"], opaque_legacy["content"])
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 4, "tool", "tool_patch", _retained_runtime_metadata(_ACP_ROOT, tool="call"),
                              content={"mode": "snapshot", "name": "Tool", "raw_output": False})
    response = (await database.read_message_export("original", owner)).model_dump(mode="json")
    schema = app.openapi()
    route = schema["paths"]["/api/sessions/{session_id}/message-export"]["get"]
    body = route["responses"]["200"]["content"]["application/json"]["schema"]
    validator = Draft202012Validator({**body, "components": schema["components"]})
    validator.validate(response)
    patch = response["messages"][-1]
    route = schema["paths"]["/api/sessions/{session_id}/messages/{seq}"]["get"]
    body = route["responses"]["200"]["content"]["application/json"]["schema"]
    detail_validator = Draft202012Validator({**body, "components": schema["components"]})
    legacy_detail = (await database.read_message_detail("original", owner, 3)).model_dump(mode="json")
    assert {field: legacy_detail[field] for field in opaque_legacy} == opaque_legacy
    assert response["messages"][-2] == legacy_detail
    detail_validator.validate(legacy_detail)
    assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
    patch_without_source = {field: value for field, value in patch.items() if field != "runtime_metadata"}
    codex = {"kind": "codex", "thread_id": "root", "turn_id": "turn",
             "root_thread_id": "root", "root_turn_id": "turn", "phase": "final_answer"}
    tool_result = {**patch, "type": "tool_result", "content": "Saved tool result"}
    for valid in (
        tool_result,
        {**tool_result, "role": "assistant", "type": "tool_use"},
        {**tool_result, "runtime_metadata": None},
        {**patch, "runtime_metadata": _retained_runtime_metadata(codex | {"item_id": "original"}, tool="call")},
    ):
        TypeAdapter(MessageRead).validate_python(valid)
        detail_validator.validate(valid)
        validator.validate({**response, "messages": [valid]})
    result_metadata = {key: value for key, value in tool_result["runtime_metadata"].items() if key != "tool_call_id"}
    invalid_tools = (
        {**tool_result, "role": "user"},
        {**tool_result, "role": "tool", "type": "tool_use"},
        {**tool_result, "runtime_metadata": result_metadata},
        {**tool_result, "runtime_metadata": {**result_metadata, "tool_call_id": None}},
        {**patch, "runtime_metadata": _retained_runtime_metadata(codex, tool="call")},
    )
    for unbound in (patch_without_source, patch_without_source | {"runtime_metadata": None}, *invalid_tools):
        assert not detail_validator.is_valid(unbound)
        assert not validator.is_valid({**response, "messages": [unbound]})
        with pytest.raises(ValidationError):
            TypeAdapter(MessageRead).validate_python(unbound)
    for content in ({"mode": "snapshot", "raw_output": False}, {"mode": "snapshot", "name": None},
                    {"mode": "update"}, {"mode": "update", "content": None}):
        invalid = {**patch, "content": content}
        assert not detail_validator.is_valid(invalid)
        assert not validator.is_valid({**response, "messages": [invalid]})
    detail_validator.validate({**patch, "content": {"mode": "update", "raw_output": None}})
    detail_validator.validate({**patch, "content": {"mode": "update", "content": []}})
    patch["runtime_metadata"]["native"] = {"thread_id": "root", "turn_id": "turn",
        "root_thread_id": "root", "root_turn_id": "turn"}
    assert not validator.is_valid(response)
    assert not detail_validator.is_valid(patch)
    native = patch["runtime_metadata"]["native"]
    text = next(message for message in response["messages"] if message["type"] == "text")
    text["runtime_metadata"] = {"request_id": "", "attempt_id": "", "native": native}
    detail_validator.validate(text)
    validator.validate({**response, "messages": [text]})
    text["runtime_metadata"] = _retained_runtime_metadata(_ACP_ROOT)
    detail_validator.validate(text)
    acp_without_group = {key: value for key, value in _ACP_ROOT.items() if key != "input_group_id"}
    agy = _ACP_ROOT | {"kind": "agy_transcript", "record_id": "saved"}
    for source, valid in ((_ACP_ROOT, True), (agy, True), (codex | {"item_id": "message"}, True),
                          (acp_without_group, False), (agy | {"input_group_id": None}, False),
                          (codex, False), (codex | {"item_id": "message", "phase": "commentary"}, False)):
        final_text = {**text, "role": "assistant",
                      "runtime_metadata": _retained_runtime_metadata(source, text_purpose="final_answer")}
        assert detail_validator.is_valid(final_text) is valid
        assert validator.is_valid({**response, "messages": [final_text]}) is valid
    final_metadata = _retained_runtime_metadata(_ACP_ROOT, text_purpose="final_answer")
    for invalid in (
        {**text, "role": "user", "runtime_metadata": final_metadata},
        {**text, "role": "assistant", "content": {"text": "not original body"}, "runtime_metadata": final_metadata},
        {**patch, "runtime_metadata": {**final_metadata, "tool_call_id": "call"}},
        {**text, "runtime_metadata": _retained_runtime_metadata(
            _ACP_ROOT, observation={"status": "running", "observation_status": "open", "coverage": "partial"},
        )},
    ):
        checks = [detail_validator.is_valid(invalid), validator.is_valid({**response, "messages": [invalid]})]
        with pytest.raises(ValidationError):
            TypeAdapter(MessageRead).validate_python(invalid)
        assert checks == [False, False]
    for key in ("request_id", "attempt_id"):
        for message in (text, patch):
            invalid = {**message, "runtime_metadata": _retained_runtime_metadata(_ACP_ROOT, tool="call") | {key: ""}}
            assert not detail_validator.is_valid(invalid)
            assert not validator.is_valid({**response, "messages": [invalid]})
    text["runtime_metadata"]["native"] = native
    assert not detail_validator.is_valid(text)
    assert not validator.is_valid({**response, "messages": [text]})
    response["messages"][-1]["runtime_metadata"] = {"request_id": "request", "attempt_id": "attempt"}
    assert not validator.is_valid(response)


@pytest.mark.parametrize("shape", ["agy", "agy-turn", "acp-turn", "missing-metadata", "null-record", "explicit-nulls"])
async def test_terminal_details_and_export_share_the_typed_reference(versioned_runtime, shape):
    from jsonschema import Draft202012Validator
    from pydantic import TypeAdapter, ValidationError

    from server.main import app
    from server.models import MessageRead

    installation, database, manager, owner = versioned_runtime
    source = _ACP_ROOT | {"kind": "agy_transcript", "record_id": "saved"}
    if shape in {"acp-turn", "explicit-nulls"}:
        source = _ACP_ROOT
    metadata = _retained_runtime_metadata(source)
    reference_source = source | {"turn_id": "synthetic"} if shape.endswith("-turn") else source
    if shape == "explicit-nulls":
        reference_source = source | {"parent_session_id": None}
    content = {"kind": "outcome", "request_id": "request", "status": "success",
               "final_answer": {"version": 1, "attempt_id": "attempt", "source": reference_source, "message_seqs": []}}
    if shape == "explicit-nulls":
        content["ticket_supplement"] = None
    if shape == "missing-metadata":
        metadata = None
    if shape == "null-record":
        metadata = {"request_id": "request", "attempt_id": "attempt", "record": None}
        content["final_answer"] = {"thread_id": "thread", "turn_id": "turn", "message_seqs": []}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "system", "result", metadata, content=content,
                              inputs={"attempt_context": {"request_id": "request", "attempt_id": "attempt"}}, terminal="request")

    schema = app.openapi()
    detail, export = [
        Draft202012Validator({
            **schema["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"],
            "components": schema["components"],
        })
        for path in ("/api/sessions/{session_id}/messages/{seq}", "/api/sessions/{session_id}/message-export")
    ]
    if shape.endswith("-turn") or shape in {"missing-metadata", "null-record"}:
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 3)
        with pytest.raises(RuntimeRecordError):
            await database.read_message_export("original", owner)
        previous_page = (await database.read_message_export("original", owner, limit=1)).model_dump(mode="json")
        row = {**previous_page["messages"][0], "role": "system", "type": "result",
               "seq": 3, "content": content, "runtime_metadata": metadata}
        with pytest.raises(ValidationError):
            TypeAdapter(MessageRead).validate_python(row)
        assert not detail.is_valid(row)
        assert not export.is_valid({**previous_page, "messages": [row]})
        legacy = {**row, "runtime_metadata": None, "content": {
            "kind": "outcome", "request_id": "request", "status": "success",
            "final_answer": {"thread_id": "thread", "turn_id": "turn", "message_seqs": []},
        }}
        TypeAdapter(MessageRead).validate_python(legacy)
        detail.validate(legacy)
        export.validate({**previous_page, "messages": [legacy]})
        if shape == "null-record":
            legacy_text = {**legacy, "role": "assistant", "type": "text", "content": "saved"}
            for candidate, valid in ((legacy_text, True), ({**legacy_text, "runtime_metadata": metadata}, False)):
                assert detail.is_valid(candidate) is valid
                assert export.is_valid({**previous_page, "messages": [candidate]}) is valid
    else:
        row = (await database.read_message_detail("original", owner, 3)).model_dump(mode="json")
        page = (await database.read_message_export("original", owner)).model_dump(mode="json")
        assert "terminal_request_id" not in row
        assert page["messages"][-1] == {**row, "terminal_request_id": "request"}
        assert row["content"] == content
        detail.validate(row)
        export.validate(page)
        browser = await get_session(manager, "original", user_id=owner, view="browser")
        assert browser.messages[-1].model_dump(mode="json")["content"] == content


@pytest.mark.parametrize(("status", "coverage", "truncated", "valid"), [
    ("unknown", "complete", False, True),
    ("unknown", "partial", True, True),
    ("running", "partial", False, False),
    ("unknown", "complete", True, False),
])
def test_work_observation_combinations_in_endpoint_schemas(status, coverage, truncated, valid):
    from jsonschema import Draft202012Validator
    from pydantic import TypeAdapter, ValidationError

    from server.main import app
    from server.models import MessageRead

    row = {"role": "system", "type": "native_subagent", "seq": 3, "attachments": [],
           "runtime_metadata": _retained_runtime_metadata(
               _ACP_ROOT, work={"card_id": "child"},
               observation={"status": status, "observation_status": "closed", "coverage": coverage, "truncated": truncated})}
    schema = app.openapi()
    detail = schema["paths"]["/api/sessions/{session_id}/messages/{seq}"]["get"]["responses"]["200"]["content"]["application/json"]
    export = schema["paths"]["/api/sessions/{session_id}/message-export"]["get"]["responses"]["200"]["content"]["application/json"]
    components = schema["components"]
    page = components["schemas"][export["schema"]["$ref"].split("/")[-1]]
    detail_validator = Draft202012Validator({**detail["schema"], "components": components})
    export_row_validator = Draft202012Validator({**page["properties"]["messages"]["items"], "components": components})
    assert detail_validator.is_valid(row) is valid
    assert export_row_validator.is_valid(row) is valid
    if valid:
        TypeAdapter(MessageRead).validate_python(row)
    else:
        with pytest.raises(ValidationError):
            TypeAdapter(MessageRead).validate_python(row)


@pytest.mark.parametrize(("kind", "child", "valid"), [
    ("tool_use", True, True),
    ("tool_use", False, False),
    ("text", False, False),
    ("result", False, True),
    ("result", True, False),
])
async def test_claude_work_and_terminal_require_their_original_subject(versioned_runtime, kind, child, valid):
    from jsonschema import Draft202012Validator
    from pydantic import TypeAdapter, ValidationError

    from server.main import app
    from server.models import MessageRead

    installation, database, _, owner = versioned_runtime
    root = {"kind": "claude", "session_id": "native-root"}
    worker = {**root, "agent_id": "worker"}
    source = worker if child else root
    terminal = kind == "result"
    work = {"card_id": "worker-card"}
    scope = {"request_id": "request", "attempt_id": "attempt"}
    if terminal:
        role = "system"
        metadata = _retained_runtime_metadata(source)
        content = {"kind": "outcome", "status": "success", "request_id": "request"}
        inputs = {"attempt_context": scope}
    else:
        role = "assistant"
        metadata = (_retained_runtime_metadata(source, work=work, tool="call") if kind == "tool_use"
                    else _retained_runtime_metadata(source, work=work, text_purpose="progress"))
        content = "Saved child activity"
        inputs = None
    row = {"role": role, "type": kind, "seq": 4, "attachments": [], "content": content,
           "runtime_metadata": metadata, "tool_input": inputs}
    schema = app.openapi()
    detail = schema["paths"]["/api/sessions/{session_id}/messages/{seq}"]["get"]["responses"]["200"]["content"]["application/json"]
    export = schema["paths"]["/api/sessions/{session_id}/message-export"]["get"]["responses"]["200"]["content"]["application/json"]
    components = schema["components"]
    page = components["schemas"][export["schema"]["$ref"].split("/")[-1]]
    detail_validator = Draft202012Validator({**detail["schema"], "components": components})
    export_row_validator = Draft202012Validator({**page["properties"]["messages"]["items"], "components": components})
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='claude-code' WHERE id='original'")
        if not terminal:
            _save_runtime_message(stored, 3, "system", "native_subagent", _retained_runtime_metadata(worker, work=work))
        _save_runtime_message(stored, 4, role, kind, metadata, content=content, inputs=inputs,
                              terminal="request" if terminal else None)
    if valid:
        TypeAdapter(MessageRead).validate_python(row)
        saved = (await database.read_message_detail("original", owner, 4)).model_dump(mode="json")
        exported = (await database.read_message_export("original", owner)).messages[-1].model_dump(mode="json")
        assert "terminal_request_id" not in saved
        identity = {"terminal_request_id": "request"} if terminal else {}
        assert exported == {**saved, **identity}
        detail_validator.validate(saved)
        export_row_validator.validate(exported)
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
    else:
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 4)
        with pytest.raises(RuntimeRecordError):
            await database.read_message_export("original", owner)
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
        assert not detail_validator.is_valid(row)
        assert not export_row_validator.is_valid(row)
        with pytest.raises(ValidationError):
            TypeAdapter(MessageRead).validate_python(row)


@pytest.mark.parametrize(("kind", "missing"), [
    ("native_subagent", None),
    ("native_subagent", "tool_input"),
    ("native_subagent", "native_thread_id"),
    ("native_subagent", "parent_thread_id"),
    ("native_subagent", "native_turn_id"),
    ("result", None),
    ("result", "tool_input"),
    ("result", "attempt_context"),
    ("result", "request_id"),
    ("result", "attempt_id"),
])
async def test_runtime_endpoints_require_work_and_attempt_evidence(versioned_runtime, kind, missing):
    from dataclasses import asdict

    from jsonschema import Draft202012Validator
    from pydantic import TypeAdapter, ValidationError

    from server.harness.codex_output import CodexNativeOutput
    from server.main import app
    from server.models import MessageRead

    installation, database, _, owner = versioned_runtime
    role, seq = "system", 3
    if kind == "native_subagent":
        output = CodexNativeOutput("request", "attempt", "root", "root-turn")
        pending, = output.observe("item/completed", {"threadId": "root", "turnId": "root-turn",
            "item": {"type": "subAgentActivity", "id": "spawn", "kind": "started", "agentThreadId": "child"}})
        inputs = asdict(pending.subagent)
        inputs.pop("runtime_metadata")
        metadata = _retained_runtime_metadata(
            {"kind": "codex", **pending.runtime_metadata["native"]}, work={"card_id": pending.subagent.card_id},
        )
        content, terminal = None, None
        if missing == "native_turn_id":
            inputs[missing] = "child-turn"
        elif missing not in {None, "tool_input"}:
            inputs.pop(missing)
    else:
        context = {"request_id": "request", "attempt_id": "attempt"}
        if missing in {"request_id", "attempt_id"}:
            context.pop(missing)
        inputs = {"attempt_context": context, "rejected_input": None}
        if missing == "attempt_context":
            inputs.pop(missing)
        metadata = _retained_runtime_metadata(_ACP_ROOT)
        content = {"kind": "outcome", "status": "success", "request_id": "request"}
        terminal = "request"
    row = {"role": role, "type": kind, "seq": seq, "attachments": [], "content": content,
           "runtime_metadata": metadata}
    if missing == "tool_input":
        inputs = None
    else:
        row["tool_input"] = inputs
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        if kind == "native_subagent":
            stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        _save_runtime_message(stored, seq, role, kind, metadata, content=content, inputs=inputs, terminal=terminal)
    schema = app.openapi()
    detail, export = [
        Draft202012Validator({
            **schema["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"],
            "components": schema["components"],
        })
        for path in ("/api/sessions/{session_id}/messages/{seq}", "/api/sessions/{session_id}/message-export")
    ]
    page = (await database.read_message_export("original", owner, limit=1)).model_dump(mode="json")
    if missing is None:
        TypeAdapter(MessageRead).validate_python(row)
        saved = (await database.read_message_detail("original", owner, seq)).model_dump(mode="json")
        exported = (await database.read_message_export("original", owner)).model_dump(mode="json")
        assert "terminal_request_id" not in saved
        identity = {"terminal_request_id": terminal} if terminal is not None else {}
        assert exported["messages"][-1] == {**saved, **identity}
        assert saved["tool_input"] == inputs
        detail.validate(saved)
        export.validate(exported)
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
    else:
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, seq)
        with pytest.raises(RuntimeRecordError):
            await database.read_message_export("original", owner)
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
        rows = [row, {**row, "tool_input": None}] if missing == "tool_input" else [row]
        for invalid in rows:
            assert not detail.is_valid(invalid)
            assert not export.is_valid({**page, "messages": [invalid]})
            with pytest.raises(ValidationError):
                TypeAdapter(MessageRead).validate_python(invalid)


def test_submission_status_schema_keeps_versioned_answer_references_out_of_legacy_branch():
    from jsonschema import Draft202012Validator
    from pydantic import ValidationError

    from server.main import app
    from server.models import TurnOutcome

    schema = app.openapi()
    route = schema["paths"]["/api/sessions/{session_id}/submissions/{client_id}"]["get"]
    response_schema = route["responses"]["200"]["content"]["application/json"]["schema"]
    submission = schema["components"]["schemas"][response_schema["$ref"].split("/")[-1]]
    terminal = next(field for field in submission["properties"].values()
                    if "TurnOutcome" in json.dumps(field))
    validator = Draft202012Validator({**terminal, "components": schema["components"]})
    legacy = {"thread_id": "root", "turn_id": "turn", "message_seqs": []}
    versioned = {"version": 1, "source": _ACP_ROOT, "attempt_id": "attempt", "message_seqs": []}
    agy_source = _ACP_ROOT | {"kind": "agy_transcript", "record_id": "saved"}
    outcome = {"kind": "outcome", "request_id": "request", "status": "success"}
    for answer in (legacy, versioned, versioned | {"source": agy_source, "message_seqs": [3, 7]}):
        record = {**outcome, "final_answer": answer}
        validator.validate(record)
        TurnOutcome.model_validate(record)
    acp_without_group = {key: value for key, value in _ACP_ROOT.items() if key != "input_group_id"}
    for answer in (legacy | {"version": 2},
                   versioned | {"message_seqs": [3, 3]},
                   legacy | versioned | {"source": _ACP_ROOT | {"turn_id": "synthetic"}},
                   versioned | {"source": acp_without_group},
                   versioned | {"source": acp_without_group | {"input_group_id": None}},
                   versioned | {"source": {"kind": "claude", "session_id": "root", "agent_id": "child"}},
                   versioned | {"source": acp_without_group | {"kind": "agy_transcript", "record_id": "saved"}}):
        record = {**outcome, "final_answer": answer}
        with pytest.raises(ValidationError):
            TurnOutcome.model_validate(record)
        assert not validator.is_valid(record)


@pytest.mark.parametrize(("kind", "same_card", "same_turn"), [
    ("text", False, True), ("tool_use", False, True), ("text", True, True), ("text", False, False),
])
async def test_codex_child_body_and_observation_share_card_identity(versioned_runtime, kind, same_card, same_turn):
    from dataclasses import asdict

    from server.harness.codex_output import CodexNativeOutput

    installation, database, _, owner = versioned_runtime
    output = CodexNativeOutput("request", "attempt", "root", "root-turn")
    pending, = output.observe("item/completed", {"threadId": "root", "turnId": "root-turn",
        "item": {"type": "subAgentActivity", "id": "spawn", "kind": "started", "agentThreadId": "child"}})
    payload = asdict(pending.subagent)
    payload.pop("runtime_metadata")
    card = {"card_id": pending.subagent.card_id}
    source = {"kind": "codex", "thread_id": "child", "turn_id": "child-turn",
              "root_thread_id": "root", "root_turn_id": "root-turn"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        _save_runtime_message(stored, 3, "system", "native_subagent", _retained_runtime_metadata(
            {"kind": "codex", **pending.runtime_metadata["native"]}, work=card), inputs=payload)
        _save_runtime_message(stored, 4, "assistant", kind, _retained_runtime_metadata(
            source | {"item_id": "body"}, tool="child-call" if kind == "tool_use" else None, work=card),
            content="Child progress")
        _save_runtime_message(stored, 5, "system", "native_subagent", _retained_runtime_metadata(
            source if same_turn else source | {"turn_id": "later"},
            work=card if same_card else {"card_id": "other"}))
    if not same_card and same_turn:
        for seq in (3, 4, 5):
            with pytest.raises(RuntimeRecordError):
                await database.read_message_detail("original", owner, seq)
        with pytest.raises(RuntimeRecordError):
            await database.load_messages("original", limit=1, newest_first=True)
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
    else:
        for seq in (3, 4, 5):
            assert (await database.read_message_detail("original", owner, seq)).seq == seq
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION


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
            _save_runtime_message(stored, seq, "system", "native_subagent", _retained_runtime_metadata(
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
            _save_runtime_message(stored, seq, "system", "native_subagent", _retained_runtime_metadata(
                {"kind": "codex", **pending.runtime_metadata["native"]},
                work={"card_id": pending.subagent.card_id, "parent_card_id": parent.subagent.card_id}), inputs=payload)
        child, = output.observe("turn/started", {"threadId": "child-4", "turn": {"id": "child-turn"}})
        for seq, event, work in ((3, parent, {}), (132, child, {"parent_card_id": parent.subagent.card_id})):
            payload = asdict(event.subagent)
            payload.pop("runtime_metadata")
            _save_runtime_message(stored, seq, "system", "native_subagent", _retained_runtime_metadata(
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
        raw = json.dumps(_retained_runtime_metadata(source, work={"card_id": f"card-{seq}"}))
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
        _save_runtime_message(stored, 3, "system", "native_subagent",
                              _retained_runtime_metadata(source, work={"card_id": "card"}))
        _save_runtime_message(stored, 4, "system", "native_subagent",
                              _retained_runtime_metadata(source, work={"card_id": "other"}))
        peer = _retained_runtime_metadata(source, work={"card_id": "other"})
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
    metadata = _retained_runtime_metadata(_ACP_ROOT, tool="call")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "tool", "tool_patch", metadata,
                              content={"mode": "snapshot", "name": "Tool"})
        _save_runtime_message(stored, 4, "tool", "tool_patch", metadata,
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
    metadata = _retained_runtime_metadata(_ACP_ROOT, tool="call")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "tool", "tool_patch", metadata,
                              content={"mode": "snapshot", "name": "Tool"})
        _save_runtime_message(stored, 4, "tool", "tool_patch", metadata,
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


@pytest.mark.parametrize("versioned", [False, True])
@pytest.mark.parametrize("supplied_snapshot", [False, True])
async def test_fork_transaction_copies_original_runtime_records(versioned_runtime, versioned, supplied_snapshot):
    installation, database, _, owner = versioned_runtime
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        if versioned:
            _save_runtime_message(stored, 3, "tool", "tool_patch", _retained_runtime_metadata(_ACP_ROOT, tool="call"),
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
            _save_runtime_message(stored, 5, "tool", "tool_patch", _retained_runtime_metadata(_ACP_ROOT, tool="call"),
                                  content={"mode": "snapshot", "name": "Conflicting opening"})
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 3)
        assert (await database.read_message_detail("fork", owner, 3)).type == "tool_patch"
        assert (await database.read_session_result("fork", "fork-proof")).outcome.status == "interrupted"


async def test_fork_commits_frozen_relations_with_its_messages(versioned_runtime):
    from server.message_relations import verify_message_relations

    installation, database, _, owner = versioned_runtime
    origin = {**_ACP_ROOT, "connection_generation": "connection"}
    original = _retained_runtime_metadata(origin, tool="before")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "tool", "tool_patch", original, content={"mode": "snapshot", "name": "Open"})
    snapshot = await database.snapshot_fork_messages("original", 3)
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE messages SET runtime_metadata=? WHERE session_id='original' AND seq=3",
                       (json.dumps(_retained_runtime_metadata(origin, tool="after")),))
        _save_runtime_message(stored, 4, "tool", "tool_patch", original, content={"mode": "snapshot", "name": "run_command"})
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
    assert (await database.read_message_detail("frozen-fork", owner, 3)).type == "tool_patch"
    with closing(sqlite3.connect(installation.db_path)) as stored:
        assert stored.execute(
            "SELECT value FROM message_runtime_relations WHERE session_id='frozen-fork' AND relation='call'",
        ).fetchall() == [("before",)]
        assert stored.execute("SELECT seq FROM message_relation_command_events WHERE session_id='frozen-fork'").fetchall() == []
        verify_message_relations(stored)


@pytest.mark.parametrize("damage", ["bare-result", "patch-input-array", "nested-nonfinite", "overflow",
                                    "duplicate-mode", "nonfinite-input", "duplicate-nested-input", "trailing-nul"])
async def test_patch_cannot_use_invalid_off_page_tool_evidence(versioned_runtime, damage):
    installation, database, _, owner = versioned_runtime
    metadata = _retained_runtime_metadata(_ACP_ROOT, tool="call")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        if damage == "bare-result":
            _save_runtime_message(stored, 3, "tool", "tool_result", metadata)
        else:
            _save_runtime_message(stored, 3, "tool", "tool_patch", metadata,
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
        _save_runtime_message(stored, 4, "tool", "tool_patch", metadata, content={"mode": "update", "raw_output": False})
    for seq in (3, 4):
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, seq)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


async def test_saved_call_rejects_an_invalid_off_page_update(versioned_runtime):
    installation, database, _, owner = versioned_runtime
    metadata = _retained_runtime_metadata(_ACP_ROOT, tool="call")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "tool", "tool_patch", metadata,
                              content={"mode": "snapshot", "name": "Tool"})
        stored.execute(
            "INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
            "VALUES('original',4,'tool','tool_patch',?,?)",
            ('{"mode":"update","raw_output":1e999}', json.dumps(metadata)),
        )
        _save_runtime_message(stored, 5, "tool", "tool_patch", metadata, content={"mode": "update", "raw_output": 0})
    with pytest.raises(RuntimeRecordError, match="invalid_runtime_record"):
        await database.read_message_detail("original", owner, 5)


@pytest.mark.parametrize("valid", [False, True])
async def test_off_page_card_uses_complete_json_keys(versioned_runtime, valid):
    installation, database, _, owner = versioned_runtime
    parent_source = _ACP_ROOT | {"session_id": "native-parent"}
    child_source = _ACP_ROOT | {"session_id": "native-child", "parent_session_id": "native-parent"}
    inputs = {"card_id\x00suffix": "wrong" if valid else "parent", "card_id": "parent" if valid else "wrong"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "system", "native_subagent",
                              _retained_runtime_metadata(parent_source, work={"card_id": "parent"}), inputs=inputs)
        _save_runtime_message(stored, 4, "system", "native_subagent", _retained_runtime_metadata(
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
    answer = ({"version": 1, "source": _ACP_ROOT, "attempt_id": "attempt", "message_seqs": []} if versioned
              else {"version\x00extra": 1, "thread_id": "root", "turn_id": "turn", "message_seqs": []})
    terminal = {"kind": "outcome", "status": "success", "request_id": "request", "final_answer": answer}
    inputs = {"attempt_context": {"request_id": "request", "attempt_id": "attempt"}}
    if versioned:
        terminal["extension"] = float("nan")
        with closing(sqlite3.connect(installation.db_path)) as stored, stored:
            _save_runtime_message(stored, 3, "system", "result", None, content=terminal, inputs=inputs, terminal="request")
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


@pytest.mark.parametrize("selected", [False, True])
async def test_versioned_result_validates_exact_selected_body_bytes(versioned_runtime, selected):
    installation, database, _, owner = versioned_runtime
    inputs = {"attempt_context": {"request_id": "request", "attempt_id": "attempt"}}
    answer = {"version": 1, "source": _ACP_ROOT, "attempt_id": "attempt", "message_seqs": [4]}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "assistant", "text", _retained_runtime_metadata(
            _ACP_ROOT, attempt="older", text_purpose="progress"), content="Previous attempt")
        _save_runtime_message(stored, 4, "assistant", "text", _retained_runtime_metadata(
            _ACP_ROOT, text_purpose="final_answer"), content="Original answer", inputs=inputs)
        _save_runtime_message(stored, 5, "system", "result", _retained_runtime_metadata(_ACP_ROOT),
                              content={"kind": "outcome", "request_id": "request", "status": "success", "final_answer": answer},
                              inputs=inputs, terminal="request")
        stored.execute("UPDATE messages SET tool_input=? WHERE session_id='original' AND seq=?",
                       ("", 4) if selected else ('{"extension": NaN}', 3))
    result = await database.read_session_result("original", "request")
    if selected:
        assert result.missing == "answer_reference_invalid" and result.fragments == ()
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 5)
    else:
        assert result.missing is None and result.fragments == ("Original answer",)
        assert (await database.read_message_detail("original", owner, 5)).seq == 5
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


async def test_off_page_terminal_cannot_supply_work_identity(versioned_runtime):
    installation, database, _, owner = versioned_runtime
    work = {"card_id": "child"}
    child = _ACP_ROOT | {"session_id": "child"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "system", "native_subagent", _retained_runtime_metadata(_ACP_ROOT, work=work))
        _save_runtime_message(stored, 4, "system", "result", _retained_runtime_metadata(child, work=work),
                              terminal="request", content={"kind": "outcome", "request_id": "request", "status": "success"},
                              inputs={"attempt_context": {"request_id": "request", "attempt_id": "attempt"}})
    with pytest.raises(RuntimeRecordError):
        await database.read_message_detail("original", owner, 3)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


@pytest.mark.parametrize("versioned_first", [False, True])
async def test_duplicate_answer_key_cannot_hide_the_versioned_reference(versioned_runtime, versioned_first):
    installation, database, _, owner = versioned_runtime
    legacy = {"thread_id": "root", "turn_id": "turn", "message_seqs": []}
    new = {"version": 1, "source": _ACP_ROOT, "attempt_id": "attempt", "message_seqs": []}
    first, last = (new, legacy) if versioned_first else (legacy, new)
    raw = ('{"kind":"outcome","status":"success","request_id":"request","final_answer":'
           + json.dumps(first) + ',"final_answer":' + json.dumps(last) + "}")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("INSERT INTO messages(session_id,seq,role,type,content,terminal_request_id) "
                       "VALUES('original',3,'system','result',?,'request')", (raw,))
    with pytest.raises(RuntimeRecordError):
        await database.read_message_detail("original", owner, 3)
    assert (await database.read_session_result("original", "request")).missing == "answer_reference_invalid"
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


@pytest.mark.parametrize("conflicting", [False, True])
async def test_ordinary_tool_call_keeps_its_codex_item_across_history_pages(versioned_runtime, conflicting):
    installation, database, _, owner = versioned_runtime
    source = {"kind": "codex", "thread_id": "root", "root_thread_id": "root", "turn_id": "turn", "root_turn_id": "turn"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        _save_runtime_message(stored, 3, "assistant", "tool_use",
                              _retained_runtime_metadata(source | {"item_id": "start"}, tool="call"))
        _save_runtime_message(stored, 5, "tool", "tool_result",
                              _retained_runtime_metadata(source | {"item_id": "different" if conflicting else "start"}, tool="call"))
    if not conflicting:
        for seq in (3, 5):
            assert (await database.read_message_detail("original", owner, seq)).seq == seq
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
        return
    for seq in (3, 5):
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, seq)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


@pytest.mark.parametrize("damage", ["root-trigger", "invalid-parent", "invalid-grandparent", "late-parent"])
async def test_saved_child_requires_the_original_parent_and_export_membership(versioned_runtime, damage):
    installation, database, _, owner = versioned_runtime
    related = damage != "root-trigger"
    parent = {"card_id": "parent", "trigger_tool_call_id": "missing-spawn"}
    child = {"card_id": "child", **({"parent_card_id": "parent"} if related else {"trigger_tool_call_id": "spawn"})}
    child_source = _ACP_ROOT | {"session_id": "child", "parent_session_id": "native-parent"}
    parent_source = _ACP_ROOT | {"session_id": "native-parent"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        if damage == "root-trigger":
            _save_runtime_message(stored, 3, "assistant", "tool_use", _retained_runtime_metadata(_ACP_ROOT, tool="spawn"))
        if damage == "invalid-grandparent":
            grandparent_source = _ACP_ROOT | {"session_id": "native-grandparent"}
            _save_runtime_message(stored, 3, "system", "native_subagent", _retained_runtime_metadata(
                grandparent_source, work={"card_id": "grandparent", "trigger_tool_call_id": "missing-spawn"}))
            _save_runtime_message(stored, 4, "system", "native_subagent", _retained_runtime_metadata(
                parent_source | {"parent_session_id": "native-grandparent"},
                work={"card_id": "parent", "parent_card_id": "grandparent"}))
        elif damage == "invalid-parent":
            _save_runtime_message(stored, 4, "system", "native_subagent",
                                  _retained_runtime_metadata(parent_source, work=parent))
        _save_runtime_message(stored, 7, "system", "native_subagent", _retained_runtime_metadata(child_source, work=child))
    if damage == "late-parent":
        page = await database.read_message_export("original", owner, limit=1)
        with closing(sqlite3.connect(installation.db_path)) as stored, stored:
            _save_runtime_message(stored, 4, "system", "native_subagent",
                                  _retained_runtime_metadata(parent_source, work={"card_id": "parent"}))
        assert (await database.read_message_detail("original", owner, 7)).seq == 7
        with pytest.raises(RuntimeRecordError):
            await database.read_message_export("original", owner, snapshot=page.snapshot, after_seq=page.next_after_seq)
        return
    with pytest.raises(RuntimeRecordError):
        await database.read_message_detail("original", owner, 7)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


@pytest.mark.parametrize("damage", ["cross-item", "user-result", "missing-call", "missing-item"])
async def test_patch_anchor_requires_original_item_and_tool_role(versioned_runtime, damage):
    installation, database, _, owner = versioned_runtime
    source = {"kind": "codex", "thread_id": "root", "root_thread_id": "root", "turn_id": "turn", "root_turn_id": "turn"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        anchor = _retained_runtime_metadata(source | {"item_id": "a"}, tool="call")
        if damage == "missing-item":
            anchor["record"]["source"] = source
        if damage in {"cross-item", "missing-item"}:
            _save_runtime_message(stored, 3, "tool", "tool_patch", anchor, content={"mode": "snapshot", "name": "Tool"})
        else:
            if damage == "missing-call":
                del anchor["tool_call_id"]
            _save_runtime_message(stored, 3, "user" if damage == "user-result" else "tool", "tool_result", anchor,
                                  content="Saved tool result")
        _save_runtime_message(stored, 4, "tool", "tool_patch", _retained_runtime_metadata(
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
    focus = _retained_runtime_metadata(_ACP_ROOT, tool="focus")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Open"})
        _save_runtime_message(stored, 4, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Conflict"})
        fields = json.dumps({key: value for key, value in focus.items() if key != "tool_call_id"})[1:]
        claim = ",".join(r'"tool_\u0063all_id":' + json.dumps(call) for call in calls)
        stored.execute("UPDATE messages SET runtime_metadata=? WHERE session_id='original' AND seq=4",
                       ("{" + claim + "," + fields,))
        _save_runtime_message(stored, 5, "tool", "tool_patch", focus, content={"mode": "update", "raw_output": 0})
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
    focus = _retained_runtime_metadata(_ACP_ROOT, tool="focus")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "tool", "tool_patch", focus,
                              content={"mode": "snapshot", "name": "Open"})
        _save_runtime_message(stored, 4, "tool", "tool_patch", focus,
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
    focus = _retained_runtime_metadata(_ACP_ROOT, tool="focus")
    legacy = {"request_id": "old", "attempt_id": "old", "native": {
        "root_thread_id": "root", "root_turn_id": "root-turn", "thread_id": "child", "turn_id": "child-turn",
    }}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Open"})
        _save_runtime_message(stored, 4, "tool", "tool_patch", focus, content={"mode": "update", "raw_output": False})
        _save_runtime_message(stored, 5, "assistant", "text", legacy, content="Saved child")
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


async def test_acp_competition_skips_other_tools_within_the_window(versioned_runtime, record_testsuite_property):
    from server.runtime_record_reads import _CommandQuery, command_launch_facts_query
    from server.runtime_records import ToolSourceKey

    installation, database, _, _ = versioned_runtime
    source = {**_ACP_ROOT, "connection_generation": "connection"}
    scope = ToolSourceKey(("acp", "root", "group"), None, None, None, "connection", None)
    query = _CommandQuery(("request", "attempt", scope), 15_000, 20_000, 2, "selected")
    sql, params = command_launch_facts_query("original", [query], None)

    previous = 0
    for total in (0, 1_000, 10_000):
        with closing(sqlite3.connect(installation.db_path)) as stored, stored:
            stored.executemany(
                "INSERT INTO messages(session_id,seq,role,type,tool_name,runtime_metadata) "
                "VALUES('original',?,'assistant','tool_use','Read',?)",
                ((i + 3, json.dumps(_retained_runtime_metadata(source, tool=f"read-{i}")))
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
    source = {**_ACP_ROOT, "connection_generation": "connection"}
    focus = _retained_runtime_metadata(source, tool="reused-call")
    with closing(sqlite3.connect(installation.db_path)) as stored:
        with stored:
            _save_runtime_message(stored, 3, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Read"})
            _save_runtime_message(stored, 4, "tool", "tool_patch", {**focus, "attempt_id": "other"},
                                  content={"mode": "snapshot", "name": "Other"})
            _save_runtime_message(stored, 5, "tool", "tool_patch", focus, content={"mode": "update", "name": "run_command"})
            _save_runtime_message(stored, 8, "tool", "tool_patch", focus, content={"mode": "update", "name": "run_command"})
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
    focus = _retained_runtime_metadata({**_ACP_ROOT, "connection_generation": "connection"}, tool="focus")
    body = character * (192 * 1024)
    # The two projected fields come after the body. Preserve both the raw
    # encoding and the original value when installing the branch transcript.
    raw = json.dumps({"raw_output": body, "mode": "update", "name": "run_command"}, ensure_ascii=False).encode(encoding)
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Open"})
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
    assert (await database.read_message_detail("wide-fork", owner, 3 + updates)).content.raw_output == body


@pytest.mark.parametrize("damage", ["replace key", "delete key", "missing index", "changed index"])
async def test_unconfirmed_history_projection_is_visible_and_rebuild_uses_original_rows(versioned_runtime, damage):
    from server.message_relations import (
        MESSAGE_RELATION_SCHEMA,
        rebuild_message_relations,
    )
    from server.sqlite_schema import statements

    installation, database, _, owner = versioned_runtime
    focus = _retained_runtime_metadata(_ACP_ROOT, tool="focus")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Open"})
        _save_runtime_message(stored, 4, "tool", "tool_patch", focus, content={"mode": "update", "raw_output": False})
        if damage in {"replace key", "delete key"}:
            edit = ("UPDATE message_runtime_relations SET value='other'" if damage == "replace key"
                    else "DELETE FROM message_runtime_relations")
            stored.execute(f"{edit} WHERE session_id='original' AND seq=3 AND relation='call'")
            _save_runtime_message(stored, 5, "assistant", "text", {**focus, "tool_call_id": None}, content="Later")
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
    metadata = _retained_runtime_metadata({**_ACP_ROOT, "connection_generation": "connection"}, tool="focus")
    with closing(sqlite3.connect(installation.db_path)) as stored:
        stored.execute(f"PRAGMA foreign_keys={foreign_keys}")
        with stored:
            for seq in (3, 4):
                _save_runtime_message(stored, seq, "tool", "tool_patch", metadata,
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


@pytest.mark.parametrize("encoding", [None, "utf-8", "utf-16-le"])
async def test_off_page_binding_expands_history_to_its_generation(versioned_runtime, encoding):
    installation, database, _, owner = versioned_runtime
    root = {"kind": "codex", "thread_id": "root", "turn_id": "root-turn",
            "root_thread_id": "root", "root_turn_id": "root-turn", "item_id": "spawn"}
    child = {**root, "thread_id": "child", "turn_id": "child-turn", "parent_thread_id": "root"}
    child.pop("item_id")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        _save_runtime_message(stored, 3, "system", "native_subagent",
                              _retained_runtime_metadata(root, work={"card_id": "card"}),
                              inputs={"native_thread_id": "child", "parent_thread_id": "root"})
        _save_runtime_message(stored, 4, "system", "native_subagent",
                              _retained_runtime_metadata(child, work={"card_id": "card"}))
        raw = json.dumps(_retained_runtime_metadata(child, work={"card_id": "card"}))
        stored.execute("UPDATE messages SET runtime_metadata=? WHERE session_id='original' AND seq=4",
                       (raw.encode(encoding) if encoding else raw,))
    assert (await database.read_message_detail("original", owner, 3)).seq == 3
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 5, "system", "native_subagent",
                              _retained_runtime_metadata(child, work={"card_id": "other"}))
    with pytest.raises(RuntimeRecordError, match="invalid_runtime_record"):
        await database.read_message_detail("original", owner, 3)


async def test_same_call_updates_do_not_load_off_page_bodies(versioned_runtime, monkeypatch):
    from server.db.transaction import TransactionCursor

    installation, database, _, owner = versioned_runtime
    focus = _retained_runtime_metadata(_ACP_ROOT, tool="focus")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Open"})
        update = json.dumps({"mode": "update", "raw_output": "x" * (128 * 1024)})
        stored.executemany("INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
                           "VALUES('original',?,'tool','tool_patch',?,?)",
                           ((seq, update, json.dumps(focus)) for seq in range(4, 132)))
        _save_runtime_message(stored, 132, "tool", "tool_patch", focus, content={"mode": "update", "raw_output": 0})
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
            ((seq, body, json.dumps(_retained_runtime_metadata(_ACP_ROOT, tool=f"call-{seq}")))
             for seq in range(3, count + 3)),
        )
        _save_runtime_message(stored, count + 3, "tool", "tool_patch",
                              _retained_runtime_metadata(_ACP_ROOT, tool="call-3"),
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
    parent_source = _ACP_ROOT | {"session_id": "native-parent"}
    child_source = _ACP_ROOT | {"session_id": "child", "parent_session_id": "native-parent"}
    parent_meta = _retained_runtime_metadata(parent_source, work=parent)
    child_meta = _retained_runtime_metadata(child_source, work=child)
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "system", "native_subagent", parent_meta)
        _save_runtime_message(stored, 4, "system", "native_subagent", child_meta)
        large = json.dumps("x" * (128 * 1024))
        stored.executemany(
            "INSERT INTO messages(session_id,seq,role,type,content,tool_input,runtime_metadata) "
            "VALUES('original',?,'assistant','text',?,?,?)",
            ((seq, large, json.dumps({"details": "x" * (8 * 1024)}), json.dumps(parent_meta if seq % 2 else child_meta))
             for seq in range(5, 133)),
        )
        _save_runtime_message(stored, 133, "system", "native_subagent", child_meta)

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
    source = _ACP_ROOT | {"session_id": "child"} if same_card else _ACP_ROOT
    evidence = {"work": {"card_id": "card"}} if same_card else {}
    focus = _retained_runtime_metadata(source, tool="focus", **evidence)
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        _save_runtime_message(stored, 3, "tool", "tool_patch", focus, content={"mode": "snapshot", "name": "Tool"})
        if same_card:
            _save_runtime_message(stored, 133, "system", "native_subagent", _retained_runtime_metadata(source, **evidence))
        body = json.dumps({"mode": "snapshot", "name": "Unrelated", "raw_output": "x" * (128 * 1024)})
        stored.executemany(
            "INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
            "VALUES('original',?,'tool','tool_patch',?,?)",
            ((seq, body, json.dumps(_retained_runtime_metadata(source, tool=f"other-{seq}", **evidence))) for seq in range(4, 132)),
        )
        _save_runtime_message(stored, 132, "tool", "tool_patch", focus, content={"mode": "update", "raw_output": 0})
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


@pytest.mark.parametrize("damage", [None, "other-item", "old-parent-turn", "duplicate-parent-card"])
async def test_nested_codex_cards_keep_the_original_parent_turn_and_spawn(versioned_runtime, damage):
    from dataclasses import asdict

    from server.harness.codex_output import CodexNativeOutput

    installation, database, _, owner = versioned_runtime
    output = CodexNativeOutput("request", "attempt", "root", "root-turn")
    output.observe("item/completed", {"threadId": "root", "turnId": "root-turn",
        "item": {"type": "subAgentActivity", "id": "first-spawn", "kind": "started", "agentThreadId": "parent"}})
    old_parent, = output.observe("turn/started", {"threadId": "parent", "turn": {"id": "previous"}})
    parent, = output.observe("turn/started", {"threadId": "parent", "turn": {"id": "current"}})
    pending, = output.observe("item/completed", {"threadId": "parent", "turnId": "current",
        "item": {"type": "subAgentActivity", "id": "nested-spawn", "kind": "started", "agentThreadId": "child"}})
    bound, = output.observe("turn/started", {"threadId": "child", "turn": {"id": "child-turn"}})
    trigger = "other" if damage == "other-item" else "spawn"
    parent_card = old_parent if damage == "old-parent-turn" else parent
    parent_id = "duplicate-parent" if damage == "duplicate-parent-card" else parent_card.subagent.card_id
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        for seq, event in ((3, old_parent), (4, parent), (8, pending), (9, bound)):
            payload = asdict(event.subagent)
            payload.pop("runtime_metadata")
            source = {"kind": "codex", **event.runtime_metadata["native"]}
            work = {"card_id": event.subagent.card_id}
            if seq >= 8:
                work.update(parent_card_id=parent_id, trigger_tool_call_id=trigger)
                payload["tool_call_id"] = trigger
            _save_runtime_message(stored, seq, "system", "native_subagent",
                                  _retained_runtime_metadata(source, work=work), inputs=payload)
        if damage == "duplicate-parent-card":
            source = {"kind": "codex", **parent.runtime_metadata["native"]}
            _save_runtime_message(stored, 7, "system", "native_subagent",
                                  _retained_runtime_metadata(source, work={"card_id": parent_id}))
        for seq, call, item, event in ((5, "spawn", "nested-spawn", parent), (6, "other", "command", parent_card)):
            source = {"kind": "codex", **event.runtime_metadata["native"], "item_id": item}
            if damage == "old-parent-turn" and call == "spawn":
                source["turn_id"] = "previous"
                event = old_parent
            card_id = parent_id if damage == "duplicate-parent-card" and call == "spawn" else event.subagent.card_id
            _save_runtime_message(stored, seq, "assistant", "tool_use", _retained_runtime_metadata(
                source, tool=call, work={"card_id": card_id}))
    if damage is None:
        for seq in (8, 9):
            assert (await database.read_message_detail("original", owner, seq)).seq == seq
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
        return
    for seq in (8, 9):
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, seq)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


@pytest.mark.parametrize(("backend", "source", "body_evidence"), [
    ("codex", {"kind": "codex", "thread_id": "thread", "turn_id": "turn",
               "root_thread_id": "thread", "root_turn_id": "turn"}, {"item_id": "body", "phase": "final_answer"}),
    ("claude-code", {"kind": "claude", "session_id": "session"}, {"message_id": "body"}),
    ("antigravity-cli", {"kind": "agy_transcript", "session_id": "session", "root_session_id": "session",
                         "record_id": "terminal", "input_group_id": "group"}, {"record_id": "body"}),
])
async def test_saved_final_reference_retains_provider_root_evidence(versioned_runtime, backend, source, body_evidence):
    installation, database, manager, owner = versioned_runtime
    answer = {"version": 1, "source": source, "attempt_id": "attempt", "message_seqs": [3]}
    outcome = {"kind": "outcome", "status": "interrupted", "request_id": "request", "final_answer": answer}
    context = {"request_id": "request", "attempt_id": "attempt"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend=? WHERE id='original'", (backend,))
        _save_runtime_message(stored, 3, "assistant", "text", _retained_runtime_metadata(
            source | body_evidence, text_purpose="final_answer"), content="")
        _save_runtime_message(stored, 4, "system", "result", _retained_runtime_metadata(source),
                              content=outcome, inputs={"attempt_context": context}, terminal="request")
    result = await database.read_session_result("original", "request")
    assert result.fragments == ("",) and result.missing is None
    assert result.outcome.status == "interrupted"
    detail = await get_session(manager, "original", user_id=owner, view="full")
    assert detail.messages[-1].model_dump()["content"] == outcome
    assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION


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


@pytest.mark.parametrize(("field", "assignment"), [
    ("mcp_servers", "'null'"),
    ("description", "CAST(X'736563726574FF' AS TEXT)"),
])
async def test_account_export_checks_only_its_selected_agent_configuration(installation, tmp_path, field, assignment):
    database = Database(installation.db_path)
    await database.initialize()
    try:
        neighbor, _ = await create_account(database, username="neighbor")
        agent = await database.get_system_agent(neighbor["id"])
    finally:
        await database.close()
    path = Path(installation.db_path)
    with closing(sqlite3.connect(path)) as stored, stored:
        owner, = stored.execute("SELECT user_id FROM sessions WHERE id='original'").fetchone()
        stored.execute(f"UPDATE agents SET {field}={assignment} WHERE id=?", (agent["id"],))
        stored.execute("UPDATE sessions SET origin='' WHERE id='original'")
    message = f"Agent {agent['id']}: invalid configuration field {field}"
    with pytest.raises(RuntimeError, match=message):
        verify_storage(installation)
    good_archive = tmp_path / "good.zip"
    export_account(installation, owner, good_archive, home=path.parent)
    restored = import_account(good_archive, home=tmp_path / "target")
    with closing(sqlite3.connect(restored.db_path)) as copied:
        assert copied.execute("SELECT id FROM users").fetchall() == [(owner,)]
        assert copied.execute("SELECT user_id FROM agents").fetchall() == [(owner,)]
        assert copied.execute("SELECT id FROM sessions").fetchall() == []
    bad_archive = tmp_path / "bad.zip"
    with pytest.raises(RuntimeError, match=message) as refused:
        export_account(installation, neighbor["id"], bad_archive, home=path.parent)
    assert str(refused.value) == message
    assert not bad_archive.exists()


@pytest.mark.parametrize(("damage", "diagnostic"), [
    ("revision", "context settings revision"),
    ("relationship", "relationships"),
])
async def test_account_export_retains_existing_full_database_checks(installation, tmp_path, damage, diagnostic):
    path = Path(installation.db_path)
    with closing(sqlite3.connect(path)) as stored, stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
        stored.execute("""INSERT INTO agents(user_id,id,name,created_at,updated_at)
                          VALUES('adjacent','neighbor','Neighbor','time','time')""")
        if damage == "revision":
            stored.execute("UPDATE agents SET context_settings_revision=-1 WHERE id='neighbor'")
        else:
            stored.execute("INSERT INTO agent_connectors VALUES('neighbor','missing-installation')")
    archive = tmp_path / "refused.zip"
    with pytest.raises(RuntimeError, match=diagnostic):
        export_account(installation, owner, archive, home=path.parent)
    assert not archive.exists()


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


async def test_full_database_backup_preserves_ignored_proof_while_account_transfer_excludes_chats(installation, tmp_path):
    baseline = '{"version":1,"paths":["private/existing"]}'
    path = Path(installation.db_path)
    database = Database(str(path))
    await database.initialize()
    try:
        fire = await _admit_periodic_schedule(database, tmp_path)
    finally:
        await database.close()
    with closing(sqlite3.connect(path)) as source, source:
        source.execute('UPDATE messages SET git_ignored_baseline=?', (baseline,))
        source.execute("""INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata)
            VALUES ('schedule-carrier',1,'tool','tool_use','{}',?)""",
                       (json.dumps({"request_id": fire.request_id, "attempt_id": "attempt", "tool_call_id": "test-tool"}),))
    backup = tmp_path / 'full-backup.db'
    transfer = tmp_path / 'account.db'
    with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup)) as target:
        source.backup(target)
        source.row_factory = sqlite3.Row
        owner = source.execute('SELECT id FROM users').fetchone()[0]
        snapshot_account(source, transfer, owner, key=master_key())
    with closing(sqlite3.connect(backup)) as reader:
        assert verify_main(reader) == CURRENT_VERSION
        assert reader.execute("SELECT git_ignored_baseline FROM messages WHERE session_id='original'").fetchall() == [(baseline,)]
        assert reader.execute("SELECT active_fire_id FROM schedules WHERE id='plan'").fetchone() == (fire.fire_id,)
        assert reader.execute("SELECT request_id FROM client_submissions WHERE session_id='schedule-carrier'").fetchone() == (fire.request_id,)
        assert reader.execute("SELECT 1 FROM message_runtime_relations WHERE session_id='schedule-carrier'").fetchone()
    with closing(sqlite3.connect(transfer)) as reader:
        assert verify_main(reader) == CURRENT_VERSION
        assert reader.execute('SELECT * FROM messages').fetchall() == []
        assert reader.execute('SELECT * FROM sessions').fetchall() == []
        assert reader.execute('SELECT * FROM schedules').fetchall() == []
        assert reader.execute('SELECT * FROM client_submissions').fetchall() == []
        assert reader.execute('SELECT * FROM message_runtime_relations').fetchall() == []
        assert reader.execute('SELECT * FROM message_relation_command_events').fetchall() == []
        assert reader.execute('SELECT writing,dirty,working_id FROM message_relation_integrity').fetchall() == [(0, 0, None)]
        assert reader.execute('SELECT id FROM users').fetchall() == [(owner,)]


@pytest.mark.parametrize("alternate_layout", [False, True])
def test_account_archive_skips_the_host_antigravity_home_even_inside_account_files(
    installation, tmp_path, monkeypatch, alternate_layout,
):
    home = Path(installation.db_path).parent
    with closing(sqlite3.connect(installation.db_path)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    account = Path(installation.users_root) / owner
    provider = account / "host-login"
    provider.mkdir()
    (provider / "history.json").write_text("source host history")
    host_home = tmp_path / "host" if alternate_layout else home
    host_home.mkdir(exist_ok=True)
    (host_home / ".gemini").symlink_to(provider, target_is_directory=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: host_home))
    (account / "provider-link").symlink_to(provider, target_is_directory=True)
    (account / "keep.md").write_text("account data")

    archive = tmp_path / "account.zip"
    export_account(installation, owner, archive, home=home)
    with zipfile.ZipFile(archive) as package:
        entries = json.loads(package.read("manifest.json"))["entries"]
        assert str((account / "keep.md").relative_to(home)) in entries
        assert not any(Path(name).is_relative_to(provider.relative_to(home)) for name in entries)
        assert str((account / "provider-link").relative_to(home)) not in entries

    destination = tmp_path / "target"
    target_provider = destination / ".gemini"
    target_provider.mkdir(parents=True)
    login = target_provider / "history.json"
    login.write_text("target host history")
    import_account(archive, home=destination)
    assert login.read_text() == "target host history"
    assert sorted(target_provider.iterdir()) == [login]
    assert not (destination / ".gemini.installation").exists()


def test_account_import_rejects_rebound_settings_inside_the_target_host_antigravity_home(installation, tmp_path):
    home = Path(installation.db_path).parent
    installation.metrics_db_path = str(home / "model-support" / "metrics.db")
    with closing(sqlite3.connect(installation.db_path)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    archive = tmp_path / "account.zip"
    export_account(installation, owner, archive, home=home)

    destination = tmp_path / "target"
    native_home = destination / "model-support"
    native_home.mkdir(parents=True)
    (destination / ".gemini").symlink_to(native_home, target_is_directory=True)
    with pytest.raises(ValueError, match="settings overlap the host Antigravity home"):
        import_account(archive, home=destination)
    assert list(native_home.iterdir()) == []
    assert not (destination / Path(installation.db_path).name).exists()


@pytest.mark.parametrize("destination", ["lock", "archive"])
@pytest.mark.parametrize("through_parent", [False, True], ids=["direct", "through-parent"])
def test_account_export_checks_the_future_antigravity_home_before_pausing(
    installation, tmp_path, monkeypatch, destination, through_parent,
):
    source = Path(installation.db_path)
    with closing(sqlite3.connect(source)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    host = tmp_path / "host"
    host.mkdir()
    monkeypatch.setenv("HOME", str(host))
    lock = source.with_name(source.name + ".owner")
    archive = tmp_path / "account.zip"
    conflict = lock if destination == "lock" else archive
    expected_home = conflict / ".." / "host-login" if through_parent else conflict
    host_alias = host / ".gemini"
    host_alias.symlink_to(expected_home, target_is_directory=True)

    @contextmanager
    def pause():
        pytest.fail("Export paused before checking its write paths")
        yield

    with pytest.raises(ValueError, match="overlap the host Antigravity home"):
        export_account(installation, owner, archive, home=source.parent, pause=pause())

    assert not lock.exists()
    assert not archive.exists()
    assert host_alias.readlink() == expected_home


@pytest.mark.parametrize("operation", ["export", "import"])
def test_account_migration_rejects_a_non_directory_in_the_antigravity_home_path(
    installation, tmp_path, monkeypatch, operation,
):
    source = Path(installation.db_path)
    with closing(sqlite3.connect(source)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    host = tmp_path / "host"
    host.mkdir()
    archive = tmp_path / "account.zip"
    if operation == "import":
        export_account(installation, owner, archive, home=source.parent)
    component = host / "component"
    component.write_text("ordinary file")
    alias = host / ".gemini"
    alias.symlink_to("component/../login")

    @contextmanager
    def pause():
        pytest.fail("Export paused before checking the host Antigravity home")
        yield

    with pytest.raises(InstallationError, match="Cannot resolve the host Antigravity home"):
        if operation == "export":
            monkeypatch.setenv("HOME", str(host))
            export_account(installation, owner, archive, home=source.parent, pause=pause())
        else:
            import_account(archive, home=host)
    assert set(host.iterdir()) == {alias, component}
    assert component.read_text() == "ordinary file"
    if operation == "export":
        assert not source.with_name(source.name + ".owner").exists()
        assert not archive.exists()


@pytest.mark.parametrize("entry_kind", ["symlink", "file", "directory"])
@pytest.mark.parametrize("through_parent", [False, True], ids=["direct", "through-parent"])
def test_account_import_checks_archive_ancestors_of_the_future_antigravity_home(
    installation, tmp_path, entry_kind, through_parent,
):
    source = Path(installation.db_path)
    with closing(sqlite3.connect(source)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    account = Path(installation.users_root) / owner
    content = account / "ordinary-content"
    for login in (content / "login", content / "vault" / "login"):
        login.mkdir(parents=True)
        (login / "history.json").write_text("copied account content")
    entry = account / "entry"
    if entry_kind == "symlink":
        entry.symlink_to(content / "vault", target_is_directory=True)
    elif entry_kind == "directory":
        entry.mkdir()
        (entry / "account.txt").write_text("ordinary account data")
    else:
        entry.write_text("ordinary account file")
    archive = tmp_path / "account.zip"
    export_account(installation, owner, archive, home=source.parent)
    destination = tmp_path / "target"
    destination.mkdir()
    published_entry = destination / entry.relative_to(source.parent)
    host_alias = destination / ".gemini"
    if through_parent:
        expected_home = published_entry / ".." / "login"
        relay = destination / "host-link"
        relay.symlink_to(expected_home.relative_to(destination), target_is_directory=True)
        host_alias.symlink_to(relay.name, target_is_directory=True)
        initial_files = {host_alias, relay}
    else:
        expected_home = published_entry / "login"
        host_alias.symlink_to(expected_home, target_is_directory=True)
        initial_files = {host_alias}
    alias_target = host_alias.readlink()

    if entry_kind == "directory":
        import_account(archive, home=destination)
        assert (published_entry / "account.txt").read_text() == "ordinary account data"
    else:
        with pytest.raises(ValueError, match="Archive overlaps the host Antigravity home"):
            import_account(archive, home=destination)
        assert set(destination.iterdir()) == initial_files
    assert host_alias.readlink() == alias_target
    assert not expected_home.exists()


@pytest.mark.parametrize("suffix", [".owner", ".import.env", ".importing"])
def test_account_import_does_not_create_derived_files_at_the_future_antigravity_home(installation, tmp_path, suffix):
    source = Path(installation.db_path)
    with closing(sqlite3.connect(source)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    archive = tmp_path / "account.zip"
    export_account(installation, owner, archive, home=source.parent)
    destination = tmp_path / "target"
    destination.mkdir()
    expected_home = destination / (source.name + suffix)
    host_alias = destination / ".gemini"
    host_alias.symlink_to(expected_home, target_is_directory=True)

    with pytest.raises(ValueError, match="overlap the host Antigravity home"):
        import_account(archive, home=destination)

    assert list(destination.iterdir()) == [host_alias]
    assert host_alias.readlink() == expected_home


async def test_publication_uses_the_same_main_database_alias_as_current_startup(installation, tmp_path):
    original = Path(installation.db_path)
    alias = tmp_path / 'main-alias.db'
    alias.symlink_to(original)
    installation.db_path = str(alias)
    before = original.read_bytes()
    assert verify_storage(installation)['main_format_version'] == CURRENT_VERSION
    assert original.read_bytes() == before


def test_account_import_rejects_an_unpacked_root_that_overlaps_target_antigravity_home(installation, tmp_path):
    home = Path(installation.db_path).parent
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
        stored.execute("UPDATE users SET extra_roots=? WHERE id=?", (json.dumps([str(home / "project")]), owner))
    archive = tmp_path / "account.zip"
    export_account(installation, owner, archive, home=home)

    destination = tmp_path / "target"
    native_home = destination / "project" / "host-login"
    native_home.mkdir(parents=True)
    login = native_home / "history.json"
    login.write_text("target history")
    (destination / ".gemini").symlink_to(native_home, target_is_directory=True)
    with pytest.raises(ValueError, match="workspace grant overlaps the host Antigravity home"):
        import_account(archive, home=destination)
    assert login.read_text() == "target history"
    assert not (destination / Path(installation.db_path).name).exists()


@pytest.mark.parametrize("variable", ["CODEX_HOME", "CLAUDE_CONFIG_DIR"])
def test_service_setup_rejects_a_provider_alias_to_antigravity_home(installation, tmp_path, monkeypatch, variable):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    native_home = tmp_path / ".gemini"
    native_home.mkdir()
    login = native_home / "history.json"
    login.write_text("target history")
    alias = tmp_path / "provider-alias"
    alias.symlink_to(native_home, target_is_directory=True)
    monkeypatch.setenv(variable, str(alias))
    with pytest.raises(InstallationError, match="overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")
    assert list(native_home.iterdir()) == [login]
    assert not (tmp_path / ".gemini.installation").exists()


@pytest.mark.parametrize("destination", ["provider-marker", "directory-marker", "owner", "profile", "environment"])
@pytest.mark.parametrize("through_parent", [False, True], ids=["direct", "through-parent"])
def test_service_setup_does_not_create_a_derived_file_at_the_future_antigravity_home(
    installation, tmp_path, monkeypatch, destination, through_parent,
):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    db_path = Path(installation.db_path)
    owner_lock = db_path.with_suffix(db_path.suffix + ".owner")
    conflict = {
        "provider-marker": tmp_path / "codex.installation",
        "directory-marker": Path(installation.users_root) / ".octopus-installation",
        "owner": owner_lock,
        "profile": db_path.with_suffix(db_path.suffix + ".service.json"),
        "environment": db_path.with_suffix(db_path.suffix + ".service.env"),
    }[destination]
    expected_home = conflict / ".." / "host-login" if through_parent else conflict
    host_alias = tmp_path / ".gemini"
    host_alias.symlink_to(expected_home, target_is_directory=True)
    assert not expected_home.exists()

    with pytest.raises(InstallationError, match="overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")

    assert host_alias.readlink() == expected_home
    assert not expected_home.exists()
    assert not conflict.exists()
    assert not owner_lock.exists()


@pytest.mark.parametrize("name", ["db_path", "metrics_db_path", "attachments_dir"])
def test_service_setup_rejects_storage_inside_antigravity_home(installation, tmp_path, monkeypatch, name):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    native_home = tmp_path / ".gemini"
    native_home.mkdir()
    login = native_home / "history.json"
    login.write_text("target history")
    alias = tmp_path / "antigravity-alias"
    alias.symlink_to(native_home, target_is_directory=True)
    setattr(installation, name, str(alias / name))
    with pytest.raises(InstallationError, match="overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")
    assert list(native_home.iterdir()) == [login]


def test_service_setup_does_not_claim_a_vault_inside_antigravity_home(installation, tmp_path, monkeypatch):
    from server.wiki.registry import registry

    native_home = tmp_path / ".gemini"
    vault = native_home / "vault"
    vault.mkdir(parents=True)
    registry.configure(None, vault, "curator")
    before = sorted(vault.iterdir())
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    with pytest.raises(InstallationError, match="Wiki vault overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")
    assert sorted(vault.iterdir()) == before
    assert not (Path(installation.users_root) / ".octopus-installation").exists()


def test_repeated_service_setup_preserves_the_owners_of_a_nested_vault(installation):
    from server.service_installation import read_service_profile
    from server.wiki.registry import registry

    with closing(sqlite3.connect(installation.db_path)) as stored:
        owner, = stored.execute("SELECT id FROM users").fetchone()
    users_root = Path(installation.users_root)
    vault = users_root / owner / "workspace" / "vault"
    vault.mkdir(parents=True)
    registry.configure(owner, vault, "curator")
    expected_state = registry.state(owner).resolve()
    database = Path(installation.db_path)
    expected_profile = database.with_name(database.name + ".service.json")

    for _ in range(2):
        profile = configure_service(installation, unit="octopus-test.service", manager="user")
        assert read_service_profile(installation) == profile
        assert (users_root / ".octopus-installation").read_text().strip() == str(expected_profile)
        assert (vault / ".octopus-installation").read_text().strip() == str(expected_profile)
        assert (vault / ".octopus-vault").read_text().strip() == str(expected_state)


def test_service_setup_rejects_registered_wiki_state_at_antigravity_home(installation, tmp_path, monkeypatch):
    from server.wiki.registry import registry

    vault = tmp_path / "notes"
    vault.mkdir()
    registry.configure("owner", vault, "curator")
    state = registry.state("owner")
    host = tmp_path / "host"
    host.mkdir()
    (host / ".gemini").symlink_to(state, target_is_directory=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: host))
    before = sorted(state.iterdir())
    with pytest.raises(InstallationError, match="Wiki state overlaps the host Antigravity home"):
        configure_service(installation, unit="octopus-test.service", manager="user")
    assert sorted(state.iterdir()) == before
    assert not (vault / ".octopus-installation").exists()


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
