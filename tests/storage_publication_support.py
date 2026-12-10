"""Shared on-disk installation and retained runtime records for publication tests."""

import json
import sqlite3
from contextlib import closing

import pytest

from server.config import settings
from server.database import Database
from server.db.schedules import ScheduleAdmission, ScheduleFire
from server.session_manager import SessionManager
from server.session_operations import source_submission_client_id
from tests.accounts import create_account
from tests.installation_settings import installation_settings


@pytest.fixture
async def installation(tmp_path, monkeypatch, _worker_master_key, initialize_without_message_prewarm):
    config, _ = installation_settings(tmp_path / 'installation')
    config.master_key = _worker_master_key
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


async def admit_periodic_schedule(database, working_dir):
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


ACP_ROOT = {"kind": "acp", "session_id": "root", "root_session_id": "root", "input_group_id": "group"}


def retained_runtime_metadata(source, *, attempt="attempt", tool=None, **evidence):
    return {"request_id": "request", "attempt_id": attempt, "tool_call_id": tool,
            "record": {"version": 1, "source": source, **evidence}}


def save_runtime_message(stored, seq, role, kind, metadata, *, content=None, inputs=None, terminal=None):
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
