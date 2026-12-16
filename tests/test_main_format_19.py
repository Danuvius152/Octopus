"""Offline retirement of settled format-18 reports and the old Agent default."""

import json
import sqlite3
from contextlib import closing

import pytest

from server.knowledge import AdmittedRequest, OwnedTaskContext, admit, encode
from tests.installation_settings import initialize_format_18


@pytest.fixture
def old_db(tmp_path):
    with closing(sqlite3.connect(tmp_path / "original.db")) as db:
        initialize_format_18(db)
        db.executescript("""
            INSERT INTO agents(rowid,user_id,id,name,is_system,created_at,updated_at)
                VALUES (41,'owner','default','Default',1,'then','then');
            INSERT INTO sessions(id,user_id,name,working_dir,created_at,agent_id,archived)
                VALUES ('chat','owner','Two reports','/tmp','then','default',1);
        """)
        yield db


def archived_report(db):
    # Format-18 archive of a queued return, before any native write.
    context = admit(session_id="chat", request_id="origin", user_id="owner", prompt="first")
    owned = OwnedTaskContext(context, AdmittedRequest(context.origin, context))
    receipt = {"request_id": "original", "version": 2, "stage": "failed", "error": "archived"}
    db.execute("""INSERT INTO research_jobs(id,session_id,question,status,phase,report_path,created_at,
        completed_at,injection_status,injected_at,delivery_receipt,knowledge_context)
        VALUES ('job','chat','first','completed','done','job.md','then','then','delivered','then',?,?)""",
        (json.dumps(receipt), encode(owned)))
    payload = {
        "operation": {"kind": "message", "content": "Saved report", "attachment_ids": [], "wiki_mode": None},
        "source": "research", "delivery_id": "research:job", "work_id": None, "trusted_request": "first",
        "knowledge": encode(context), "order": 1, "priority": False, "attachments": [],
    }
    db.execute("""INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,
        receipt,payload,execution_state,execution_owner,reason_code)
        VALUES ('chat','research:research:job','digest','original','{"accepted":true,"disposition":"accepted"}',
                ?,'withdrawn','original','archived')""", (json.dumps(payload),))
    db.commit()


@pytest.mark.parametrize("damage", [
    "UPDATE research_jobs SET status='running'",
    "UPDATE research_jobs SET injection_status='unknown'",
    "UPDATE research_jobs SET delivery_receipt=NULL",
    "UPDATE research_jobs SET delivery_receipt=json_set(delivery_receipt,'$.request_id','someone-else')",
    "UPDATE research_jobs SET delivery_receipt=json_set(delivery_receipt,'$.stage','queued','$.browser_confirmed_version',2)",
    "UPDATE research_jobs SET delivery_receipt=json_set(delivery_receipt,'$.stage','processing')",
    "UPDATE research_jobs SET delivery_receipt=json_set(delivery_receipt,'$.stage','unknown')",
    "UPDATE research_jobs SET delivery_receipt=json_set(delivery_receipt,'$.stage','recording_unconfirmed')",
    "UPDATE research_jobs SET delivery_receipt=json_set(delivery_receipt,'$.stage','processed')",
    "UPDATE client_submissions SET execution_state='running'",
    "UPDATE client_submissions SET execution_state='done'",
    "UPDATE client_submissions SET delivery_state='unknown'",
    "UPDATE client_submissions SET execution_owner='wrong'",
    "UPDATE client_submissions SET receipt=json_set(receipt,'$.disposition','steered')",
    "UPDATE client_submissions SET payload=json_set(payload,'$.delivery_id','research:other')",
    "UPDATE client_submissions SET receipt=NULL",
    "UPDATE sessions SET user_id='wrong'",
    "DELETE FROM client_submissions",
    "DELETE FROM research_jobs",
])
def test_unsettled_source_never_loses_receipts(old_db, damage):
    archived_report(old_db)
    old_db.execute(damage)
    old_db.commit()
    before = list(old_db.iterdump())
    from scripts.upgrade_main_18_to_19 import verify_settlement

    with pytest.raises(RuntimeError, match="Research"):
        verify_settlement(old_db)
    assert list(old_db.iterdump()) == before


@pytest.mark.parametrize("damage", [
    "UPDATE client_submissions SET execution_owner=NULL",
    "UPDATE client_submissions SET delivery_state='none'",
    "UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].input_id','other')",
    "UPDATE sessions SET backend='claude-code'",
])
def test_original_native_acceptance_must_match_processed_return(old_db, damage):
    from scripts.upgrade_main_18_to_19 import verify_settlement

    archived_report(old_db)
    old_db.execute("UPDATE sessions SET backend='codex'")
    old_db.execute("""UPDATE client_submissions SET native_inputs='[{"transport":"codex-app-server",
        "attempt_id":"attempt","input_id":"original","rpc_id":"rpc","thread_id":"thread","turn_id":"turn",
        "state":"accepted","acceptance_source":"start_response"}]'""")
    with pytest.raises(RuntimeError, match="Research"):
        verify_settlement(old_db)
    old_db.execute("""UPDATE research_jobs SET delivery_receipt=json_set(delivery_receipt,
        '$.stage','processed','$.processed_at','then','$.error',NULL)""")
    old_db.execute("UPDATE client_submissions SET execution_state='done',delivery_state='confirmed',reason_code=NULL")
    old_db.execute("""INSERT INTO messages(session_id,seq,role,type,terminal_request_id,content)
        VALUES ('chat',1,'assistant','result','original',
        '{"kind":"outcome","request_id":"original","operation":"message","status":"success"}')""")
    verify_settlement(old_db)
    old_db.execute(damage)
    with pytest.raises(RuntimeError, match="Research"):
        verify_settlement(old_db)


def test_failed_return_needs_complete_recording_before_commit(old_db):
    from scripts.upgrade_main_18_to_19 import convert

    archived_report(old_db)
    old_db.execute("UPDATE client_submissions SET execution_state='done',delivery_state='confirmed',reason_code=NULL")
    old_db.execute("""INSERT INTO messages(session_id,seq,role,type,terminal_request_id,content)
        VALUES ('chat',1,'assistant','result','original',
        '{"kind":"outcome","request_id":"original","operation":"message","status":"failed",
          "recording_integrity":"incomplete","recording_issues":{"native_collection_incomplete":1}}')""")
    old_db.commit()
    with closing(sqlite3.connect(":memory:")) as backup:
        old_db.backup(backup)
        with pytest.raises(RuntimeError, match="Research"):
            convert(old_db, backup)
    assert old_db.execute("PRAGMA user_version").fetchone() == (18,)
    assert old_db.execute("SELECT id FROM research_jobs").fetchall() == [("job",)]
    old_db.execute("""UPDATE messages SET content=json_set(content,
        '$.recording_integrity','complete','$.recording_issues',json('{}'))""")
    old_db.commit()
    with closing(sqlite3.connect(":memory:")) as backup:
        old_db.backup(backup)
        convert(old_db, backup)
    assert old_db.execute("PRAGMA user_version").fetchone() == (19,)


def test_settled_archive_and_unsubmitted_failures_can_retire(old_db):
    archived_report(old_db)
    for status in ("failed", "cancelled", "interrupted"):
        old_db.execute("""INSERT INTO research_jobs(id,session_id,question,status,created_at,completed_at)
            VALUES (?,'chat','never submitted',?,'then','then')""", (status, status))
    old_db.commit()
    from scripts.upgrade_main_18_to_19 import verify_settlement

    verify_settlement(old_db)


def related_agents(db):
    db.executescript("""
        INSERT INTO users(id,username,password_hash,created_at)
            VALUES ('owner','first','test','then'),('other','second','test','then');
        INSERT INTO connector_installations(id,kind,user_id,label,auth_type,created_at)
            VALUES ('linked','gmail','owner','mail','oauth','then');
        INSERT INTO agent_connectors VALUES ('default','linked');
        INSERT INTO applications(id,user_id,name,agent_id,app_dir,created_at,updated_at)
            VALUES ('app','owner','app','default','/app','then','then');
        INSERT INTO agents(rowid,id,user_id,name,mcp_servers,tool_allow,archived,system_prompt,created_at,updated_at)
            VALUES (53,'single','other','Only','["research"]','mcp__research__deep_research',1,'research','a','b'),
                   (71,'empty','other','None','[]','',0,'','a','b'),
                   (77,'mixed','owner','Mix','["other","research","bg","research-x"]','',0,'','a','b');
    """)


def test_converted_layout_and_retained_facts(old_db):
    archived_report(old_db)
    related_agents(old_db)
    from scripts import upgrade_main_18_to_19 as upgrade
    from server.storage_verification import verify_main

    with closing(sqlite3.connect(":memory:")) as backup:
        old_db.backup(backup)
        upgrade.convert(old_db, backup)
        assert old_db.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert verify_main(old_db) == 19
        assert not old_db.execute("SELECT name FROM sqlite_schema WHERE name LIKE '%research%'").fetchall()
        assert old_db.execute("SELECT rowid,id,mcp_servers FROM agents ORDER BY rowid").fetchall() == [
            (41, "default", '["ask","bg","ask_agent","schedule"]'),
            (53, "single", '[]'), (71, "empty", '[]'), (77, "mixed", '["other","bg","research-x"]'),
        ]
        assert old_db.execute("SELECT tool_allow,system_prompt,archived FROM agents WHERE id='single'").fetchone() == (
            "mcp__research__deep_research", "research", 1,
        )
        for table in ("agent_connectors", "applications", "sessions", "client_submissions"):
            sql = f"SELECT rowid,* FROM {table}"
            assert old_db.execute(sql).fetchall() == backup.execute(sql).fetchall()
        assert backup.execute("SELECT id FROM research_jobs").fetchall() == [("job",)]
        old_db.execute("INSERT INTO agents(id,name,created_at,updated_at) VALUES('new','N','t','t')")
        assert old_db.execute("SELECT mcp_servers FROM agents WHERE id='new'").fetchone() == (
            '["ask","bg","ask_agent","schedule"]',
        )


async def test_converted_report_remains_read_only_after_unarchive(old_db, tmp_path):
    from scripts import upgrade_main_18_to_19 as upgrade
    from server.database import Database
    from server.session_manager import SessionManager
    from server.sessions.client_submissions import submission_status

    archived_report(old_db)
    old_db.execute("INSERT INTO users(id,username,password_hash,created_at) VALUES ('owner','first','test','then')")
    old_db.execute("UPDATE sessions SET working_dir=?", (str(tmp_path),))
    old_db.commit()
    with closing(sqlite3.connect(":memory:")) as backup:
        old_db.backup(backup)
        upgrade.convert(old_db, backup)
    old_db.close()
    database = Database(str(tmp_path / "original.db"))
    await database.initialize()
    try:
        manager = SessionManager()
        await manager.initialize(database)
        await manager.unarchive_session("chat", "owner")
        saved = await submission_status(manager, "chat", "research:research:job")
        assert saved["request_id"] == "original" and saved["accepted"]
        assert saved["execution"]["reason_code"] == "archived"
        assert not saved["execution"]["recoverable_input"]
        assert not manager.dispatch_snapshot("chat")["items"]
    finally:
        await database.close()


@pytest.mark.parametrize("loss", ["DELETE FROM agent_connectors", "UPDATE applications SET agent_id=NULL"])
def test_relation_loss_rolls_back_even_with_clean_foreign_keys(old_db, monkeypatch, loss):
    related_agents(old_db)
    from scripts import upgrade_main_18_to_19 as upgrade

    original = upgrade._replace_schema

    def damage(db):
        assert db.in_transaction and db.execute("PRAGMA foreign_keys").fetchone() == (0,)
        original(db)
        db.execute(loss)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()

    monkeypatch.setattr(upgrade, "_replace_schema", damage)
    with closing(sqlite3.connect(":memory:")) as backup:
        old_db.backup(backup)
        with pytest.raises(RuntimeError, match="retained"):
            upgrade.convert(old_db, backup)
        assert old_db.execute("PRAGMA foreign_keys").fetchone() == (1,)
        assert old_db.execute("PRAGMA user_version").fetchone() == (18,)
        assert list(old_db.iterdump()) == list(backup.iterdump())
