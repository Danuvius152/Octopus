"""Tests for the POST /api/sessions/import endpoint."""

import asyncio
import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from server.agent_manager import AgentManager
from server.database import Database
from server.db.schema import CURRENT_VERSION
from server.db.transaction import Transaction
from server.deps import set_user_manager
from server.main import app
from server.session_manager import SessionManager, session_manager
from server.storage_verification import verify_main
from server.users import UserManager
from tests.accounts import create_account
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.claude_runtime import inputs as claude_inputs
from tests.claude_runtime import simulate_missing_history
from tests.session_api import session_client

_ATTACHMENT = {"id": "imported-file", "filename": "notes.txt", "size": 5, "mime_type": "text/plain"}
_TRANSCRIPT = {
    "name": "Complete history",
    "claude_session_id": "original-native-id",
    "messages": [
        {"role": "user", "type": "text", "content": "First", "seq": 20, "attachments": [_ATTACHMENT],
         "created_at": "2026-11-02T14:50:00+00:00"},
        {"role": "assistant", "type": "text", "content": "Second", "seq": 3},
        {"role": "user", "type": "text", "content": "Third", "seq": 15},
    ],
}


@pytest.fixture
async def client(tmp_path):
    db = Database(str(tmp_path / "import.db"))
    await db.initialize()
    _, token = await create_account(db, username="import-owner")
    session_manager.sessions.clear()
    session_manager._admission_closed = False
    await session_manager.initialize(db)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test", headers={"Authorization": f"Bearer {token}"}) as c:
        yield c

    await db.close()


async def test_claude_handoff_only_lossless_paths_reach_showme(client, tmp_path):
    from server.cli import build_import_payload
    from server.showme_ai import resolve_showme_reference

    target = tmp_path / "report�.md"
    target.write_text("a real file")
    path = tmp_path / "history.jsonl"
    path.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "name": "Write", "id": "w",
         "input": {"file_path": str(target).replace("�", "\ud800")}},
        {"type": "tool_use", "name": "Read", "id": "r", "input": {"file_path": str(target)}},
    ]}}))
    reply = await client.post("/api/sessions/import", json=build_import_payload(path))
    assert reply.status_code == 201, reply.text
    saved = await client.get(f"/api/sessions/{reply.json()['id']}/message-export")
    messages = saved.json()["messages"]
    assert [m["tool_input"]["file_path"] for m in messages] == [str(target), str(target)]

    async def check_prompt(context):
        assert f"Assistant used Read with path={str(target)!r}" in context.prompt
        assert "Assistant used Write" not in context.prompt
        return json.dumps({"path": str(target)})

    result = await resolve_showme_reference("the report", harness=None, runner=check_prompt, model=None,
                                            credential=None, working_dir=str(tmp_path), messages=messages)
    assert result.path == str(target)


async def test_claude_handoff_isolates_unsavable_tools_before_pairing(client, tmp_path):
    from server.cli import build_import_payload

    path = tmp_path / "history.jsonl"
    times = ["2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z", "2026-01-01T00:00:02Z"]
    rows = [
        ("user", "before"),
        ("assistant", [
            {"type": "tool_use", "id": "bad", "name": "Read", "input": {"nested": ["OVERFLOW"]}},
            {"type": "tool_use", "id": "deep", "name": "Read", "input": {"nested": "DEEP"}},
            {"type": "text", "text": "valid sibling"},
            {"type": "tool_use", "id": "ok", "name": "Read", "input": {"nested": [1e100]}},
        ]),
        ("user", [
            {"type": "tool_result", "tool_use_id": "ok",
             "content": [{"type": "text", "text": "wrong", "extra": {"value": "OVERFLOW"}}]},
            {"type": "tool_result", "tool_use_id": "ok", "content": "matched"},
            {"type": "text", "text": "after"},
        ]),
    ]
    path.write_text("\n".join(
        json.dumps({"type": role, "timestamp": when, "message": {"role": role, "content": content}})
        for when, (role, content) in zip(times, rows, strict=True)
    ).replace('"OVERFLOW"', "1e400").replace('"DEEP"', "[" * 260 + "1" + "]" * 260))
    payload = build_import_payload(path)
    reply = await client.post("/api/sessions/import", content=json.dumps(payload),
                              headers={"Content-Type": "application/json"})
    assert reply.status_code == 201, reply.text
    messages = reply.json()["messages"]
    assert [(row["role"], row["content"], row["created_at"]) for row in messages] == [
        ("user", "before", times[0]), ("assistant", "valid sibling", times[1]),
        ("assistant", "matched", times[1]), ("user", "after", times[2]),
    ]
    assert messages[2]["tool_input"] == {"nested": [1e100]}


async def test_claude_handoff_selects_importable_history_and_keeps_unicode(client, tmp_path):
    from server.cli import build_import_payload

    bad = {"sessionId": "-bad", "cwd": "/wrong", "timestamp": "wrong", "type": "user",
           "message": {"role": "user", "content": "wrong"}}
    good = {"sessionId": "real", "timestamp": "2026-01-01T00:00:00Z",
            "type": "user", "message": {"role": "user", "content": "ask\ud800🐙"}}
    runtime = {"request_id": "req", "attempt_id": "a", "tool_call_id": "t"}
    rows = [bad] * 4 + [
        good,
        {**good, "type": "assistant", "octopusRuntime": runtime,
         "message": {"role": "assistant", "content": [{"type": "tool_use", "name": "Read"}]}},
        {**good, "octopusRuntime": runtime, "message": {"role": "user", "content": [
            {"type": "tool_result", "content": "wrong", "octopusRuntime": {}},
            {"type": "tool_result", "content": "data"},
        ]}},
    ]
    path = tmp_path / "unknown.jsonl"
    path.write_text("\n".join(map(json.dumps, rows)))
    payload = build_import_payload(path)
    assert payload["claude_session_id"] == "real"
    assert payload["name"] == "Handoff: ask�🐙" and payload["working_dir"] is None
    reply = await client.post("/api/sessions/import", json=payload)
    assert reply.status_code == 201, reply.text
    question, tool = reply.json()["messages"]
    assert (question["content"], question["created_at"]) == ("ask�🐙", good["timestamp"])
    assert tool["type"] == "tool_use" and tool["content"] == "data"
    assert tool["runtime_metadata"]["tool_call_id"] == "t"


@pytest.mark.asyncio
async def test_import_basic(client):
    resp = await client.post(
        "/api/sessions/import",
        headers=client.headers,
        json={
            "name": "Imported",
            "messages": [
                {"role": "user", "type": "text", "content": "hello"},
                {"role": "assistant", "type": "text", "content": "hi there"},
            ],
        },
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["name"] == "Imported"
    assert data["message_count"] == 2
    assert len(data["messages"]) == 2


@pytest.mark.parametrize("typed", [False, True])
async def test_import_retains_an_unbound_acp_group_extension(client, tmp_path, typed):
    extension = {"acp_input_group": {"comment": "Legacy application extension"}}
    payload = {"name": "Legacy result", "typed_transcript": typed, "messages": [
        {"seq": 0, "role": "system", "type": "result", "content": {"note": "Unbound result"}, "tool_input": extension},
    ]}
    response = await client.post("/api/sessions/import", json=payload)
    assert response.status_code == 201, response.text
    session = response.json()["id"]
    exported = await client.get(f"/api/sessions/{session}/message-export")
    assert exported.status_code == 200, exported.text
    result, = exported.json()["messages"]
    assert result["tool_input"] == extension
    with closing(sqlite3.connect(tmp_path / "import.db")) as stored:
        assert verify_main(stored) == CURRENT_VERSION


async def test_imported_compact_result_remains_readable_and_passes_full_storage_verification(client, tmp_path):
    outcome = {"kind": "outcome", "operation": "compact", "request_id": "external-compact", "status": "success",
               "compact": {"effect": "unknown", "provider_extension": {"detail": "retained history"}}}
    external_context = {"attempt_context": {"request_id": "external-compact", "attempt_id": "external"}}
    external_input = external_context | {
        "copied_compact": {"request_id": "external-compact"}, "imported_compact": "source-label",
    }
    response = await client.post("/api/sessions/import", json={
        "name": "Imported compaction history",
        "messages": [
            {"role": "system", "type": "result", "content": outcome, "tool_input": external_input,
             "runtime_metadata": {"request_id": "external-compact", "attempt_id": "external",
                                  "compact_copy_request_id": "external-compact"}},
            {"role": "assistant", "type": "tool_use", "tool_name": "fixture_tool", "tool_input": external_input},
        ],
    })
    assert response.status_code == 201, response.text
    imported_id = response.json()["id"]
    existing_input = {**external_input, "imported_compact": "older-source-label"}
    # A preexisting ordinary import may already use this application-defined key.
    with closing(sqlite3.connect(tmp_path / "import.db")) as stored, stored:
        saved, = stored.execute("SELECT tool_input FROM messages WHERE session_id=? AND seq=0", (imported_id,)).fetchone()
        assert json.loads(saved) == external_input
        stored.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=0",
                       (json.dumps(existing_input), imported_id))
    detail = await client.get(f"/api/sessions/{imported_id}")
    assert detail.status_code == 200, detail.text
    imported = detail.json()["messages"][0]
    assert imported["content"] == outcome and imported["tool_input"] == existing_input
    assert "compact_copy_request_id" not in imported["runtime_metadata"]
    session = session_manager.sessions[imported_id]
    database = session_manager.input_database()
    await database.create_fork_session(fork_id="external-fork", name="Import fork", working_dir=str(tmp_path),
        created_at=session.created_at, parent_id=imported_id, backend=session.backend, user_id=session.user_id,
        agent_id=session.agent_id, credential_id=None, resume_id=None, fork_after_seq=1)
    copied, tool = await database.load_messages("external-fork")
    assert copied["content"] == outcome and copied["tool_input"] == existing_input
    assert tool["tool_input"] == external_input
    with closing(sqlite3.connect(tmp_path / "import.db")) as reader:
        assert verify_main(reader) == CURRENT_VERSION


async def test_import_preserves_legacy_metadata_and_rejects_a_versioned_runtime_record(client, tmp_path):
    legacy = {"request_id": "external", "attempt_id": "external-attempt", "tool_call_id": "known-tool"}
    row = {"role": "assistant", "type": "text", "content": "Imported history", "runtime_metadata": legacy}
    response = await client.post("/api/sessions/import", json={"name": "legacy", "messages": [row]})
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    saved = await client.get(f"/api/sessions/{session_id}")
    assert saved.json()["messages"][0]["runtime_metadata"] == {**legacy, "native": None, "receipt": None}

    record = {"version": 1, "source": {"kind": "acp", "session_id": "root", "root_session_id": "root"}}
    response = await client.post("/api/sessions/import", json={"name": "new", "backend": "antigravity-cli",
        "messages": [{**row, "runtime_metadata": {**legacy, "record": record}}]})
    assert response.status_code == 400 and response.json()["detail"] == "versioned_history_requires_typed_transcript"
    with closing(sqlite3.connect(tmp_path / "import.db")) as stored, stored:
        assert stored.execute("SELECT name FROM sessions").fetchall() == [("legacy",)]
        stored.execute("UPDATE messages SET runtime_metadata=? WHERE session_id=?",
                       (json.dumps({**legacy, "record": record}), session_id))
    saved = await client.get(f"/api/sessions/{session_id}/messages", params={"before_seq": 1})
    assert saved.status_code == 409 and saved.json()["detail"] == {"code": "invalid_runtime_record"}


@pytest.mark.parametrize("message", [
    {"role": "tool", "type": "tool_patch", "content": {"mode": "snapshot", "name": "Tool"}},
    {"role": "system", "type": "result", "content": {
        "request_id": "original", "status": "success", "final_answer": {"version": 1, "message_seqs": []},
    }},
])
async def test_untyped_import_cannot_install_versioned_messages_without_other_evidence(client, tmp_path, message):
    response = await client.post("/api/sessions/import", json={"messages": [message]})
    assert response.status_code == 400 and response.json()["detail"] == "versioned_history_requires_typed_transcript"
    with closing(sqlite3.connect(tmp_path / "import.db")) as stored:
        assert stored.execute("SELECT count(*) FROM messages").fetchone() == (0,)


async def test_untyped_history_keeps_opaque_terminal_response_extensions(client):
    inputs = {"native_responses": {"ordinary_extension": True},
              "prior_native_response_attempts": ["extension"], "native_response_evidence": {"status": 7}}
    response = await client.post("/api/sessions/import", json={"messages": [
        {"role": "system", "type": "result", "content": {"status": "failed"}, "tool_input": inputs},
    ]})
    assert response.status_code == 201, response.text
    assert response.json()["messages"][0]["tool_input"] == inputs


@pytest.mark.parametrize("typed", [False, True])
async def test_legacy_question_form_extensions_survive_import_and_full_storage_verification(client, tmp_path, typed):
    inputs = {"questions": [{"question": "Original question"}], "form": {"layout": "inline"}}
    resolution = {"question_resolution": {"question_id": "original-question", "form_answer": {"format": "ordinary"}}}
    messages = [
        {"role": "assistant", "type": "question_request", "seq": 0, "tool_use_id": "original-question", "tool_input": inputs},
        {"role": "user", "type": "question_answer", "seq": 1, "tool_use_id": "original-question",
         "content": "Saved answer", "tool_input": resolution},
    ]
    reply = await client.post("/api/sessions/import", json={"typed_transcript": typed, "messages": messages})
    assert reply.status_code == 201, reply.text
    assert [message["tool_input"] for message in reply.json()["messages"]] == [inputs, resolution]
    with closing(sqlite3.connect(tmp_path / "import.db")) as reader:
        assert verify_main(reader) == CURRENT_VERSION
        stored = reader.execute("SELECT tool_input FROM messages WHERE session_id=? ORDER BY seq", (reply.json()["id"],))
        assert [json.loads(raw) for (raw,) in stored] == [inputs, resolution]


async def test_typed_transcript_restores_sparse_answer_and_terminal_across_pages(claude_runtime, tmp_path):
    manager, db, seed, _, _ = claude_runtime
    token = await UserManager(db).issue_token(seed.user_id)
    async with session_client(manager, bearer=token) as client:
        request = "original-request"
        scope = {"request_id": request, "attempt_id": "original-attempt"}
        source = {"kind": "claude", "session_id": "native", "message_id": "verified-message"}
        metadata = {**scope, "record": {"version": 1, "source": source}}
        outcome = {"kind": "outcome", "request_id": request, "status": "success", "ticket_supplement": "adopted",
                   "final_answer": {"version": 1, "source": source, "attempt_id": scope["attempt_id"], "message_seqs": [9]}}
        payload = {"name": "Typed", "working_dir": str(tmp_path), "typed_transcript": True, "messages": [
            {"seq": 4, "role": "user", "type": "text", "content": "original question",
             "tool_input": {"request_context": {"request_id": request, "source": "handoff"}}},
            {"seq": 9, "role": "assistant", "type": "text", "content": "Saved answer",
             "runtime_metadata": {**metadata, "record": {**metadata["record"], "text_purpose": "final_answer"}}},
            {"seq": 12, "role": "system", "type": "result", "content": outcome, "runtime_metadata": metadata,
             "terminal_request_id": request, "tool_input": {"attempt_context": scope, "ticket_supplement_receipt": {}}},
            {"seq": 19, "role": "system", "type": "result", "terminal_request_id": "compact-request",
             "content": {"kind": "outcome", "operation": "compact", "request_id": "compact-request",
                         "status": "success", "compact": {"effect": "applied"}},
             "tool_input": {"attempt_context": {"request_id": "compact-request", "attempt_id": "compact-attempt"},
                            "copied_compact": {"source_session_id": "untrusted"}}},
        ]}
        original = await client.post("/api/sessions/import", json=payload)
        assert original.status_code == 201, original.text
        url = f"/api/sessions/{original.json()['id']}/message-export"
        first = await client.get(url, params={"limit": 2})
        assert first.status_code == 200, first.text
        page = first.json()
        tail = await client.get(url, params={"snapshot": json.dumps(page["snapshot"]), "after_seq": page["next_after_seq"]})
        assert tail.status_code == 200, tail.text
        records = [*page["messages"], *tail.json()["messages"]]
        assert [m["seq"] for m in records] == [4, 9, 12, 19]
        assert records[2]["terminal_request_id"] == request
        assert "ticket_supplement" not in records[2]["content"] and records[0]["tool_input"] is None
        assert "ticket_supplement_receipt" not in records[2]["tool_input"]
        assert "copied_compact" not in records[3]["tool_input"]
        copy = await client.post("/api/sessions/import", json={**payload, "messages": records})
        assert copy.status_code == 201, copy.text
        assert copy.json()["next_message_seq"] == 20
        sid = copy.json()["id"]
        submit = await client.post(f"/api/sessions/{sid}/submissions", json={"client_request_id": "append-after-import",
            "expected_backend": "claude-code",
            "operation": {"kind": "message", "content": "Continue the sparse transcript", "attachment_ids": []}})
        assert submit.status_code == 200 and submit.json()["accepted"], submit.text
        async with asyncio.timeout(5):
            while True:
                status = await client.get(f"/api/sessions/{sid}/submissions/append-after-import")
                assert status.status_code == 200, status.text
                if append_outcome := status.json().get("outcome"):
                    assert append_outcome["status"] == "success", status.text
                    break
                await asyncio.sleep(.01)
        detail = (await client.get(f"/api/sessions/{sid}")).json()
        assert detail["message_count"] == len(detail["messages"]) == await db.count_messages(sid)
        assert [message["seq"] for message in detail["messages"][:5]] == [4, 9, 12, 19, 20]
        assert detail["messages"][4]["content"].endswith("Continue the sparse transcript")
        reopened = Database(db._db_path)
        await reopened.initialize()
        try:
            saved = await reopened.read_session_result(copy.json()["id"], request)
            assert saved.missing is None and saved.reply_text() == "Saved answer" and saved.message_seqs == (9,)
            compact = await reopened.get_committed_terminal(copy.json()["id"], "compact-request")
            assert compact == records[3]["content"]
            assert await reopened.get_submission_for_request(copy.json()["id"], "compact-request") is None
        finally:
            await reopened.close()

        bad_reference = {**records[2], "content": {**records[2]["content"],
            "final_answer": {**records[2]["content"]["final_answer"], "message_seqs": [8]}}}
        weakened_reference = {**records[2], "content": {**records[2]["content"], "final_answer": {
            **records[2]["content"]["final_answer"], "source": {"kind": "claude", "session_id": "native"},
        }}}
        wrong_body = {**records[1], "runtime_metadata": {**records[1]["runtime_metadata"], "record": {
            **records[1]["runtime_metadata"]["record"], "source": {**source, "message_id": "other-message"},
        }}}
        bad_compact = {**records[3], "content": {**records[3]["content"], "compact": {"effect": "unknown"}}}
        for bad in ([records[0], {**records[1], "seq": 4}, records[2]], [*records[:2], bad_reference],
                    [*records[:2], weakened_reference], [records[0], wrong_body, *records[2:]], [*records[:3], bad_compact]):
            response = await client.post("/api/sessions/import", json={**payload, "messages": bad})
            assert response.status_code == 400, response.text
        duplicate_key = json.dumps(payload).replace('"seq": 4', '"seq": 2, "seq": 4')
        refused = await client.post("/api/sessions/import", content=duplicate_key, headers={"Content-Type": "application/json"})
        assert refused.status_code == 400, refused.text
        with closing(sqlite3.connect(db._db_path)) as reader:
            assert reader.execute("SELECT count(*) FROM sessions").fetchone() == (3,)
            assert verify_main(reader) == CURRENT_VERSION


async def test_typed_transcript_checks_legacy_codex_reference_in_mixed_history(client, tmp_path, request):
    messages = []
    for request_id, seq, versioned in (("legacy", 4, False), ("versioned", 12, True)):
        scope = {"request_id": request_id, "attempt_id": "attempt"}
        source = {"thread_id": "thread", "root_thread_id": "thread", "turn_id": request_id, "root_turn_id": request_id}
        item = {**source, "phase": "final_answer", "item_id": f"{request_id}-item"}
        answer = {"thread_id": "thread", "turn_id": request_id, "message_seqs": [seq]}
        metadata = {**scope, "native": item}
        terminal_metadata = {}
        if versioned:
            source = {"kind": "codex", **source}
            answer = {"version": 1, "source": source, "attempt_id": "attempt", "message_seqs": [seq]}
            metadata = {**scope, "record": {"version": 1, "source": {"kind": "codex", **item},
                                             "text_purpose": "final_answer"}}
            terminal_metadata = {"runtime_metadata": {**scope, "record": {"version": 1, "source": source}}}
        messages.extend([
            {"seq": seq, "role": "assistant", "type": "text", "content": request_id, "runtime_metadata": metadata},
            {"seq": seq + 1, "role": "system", "type": "result", "terminal_request_id": request_id,
             "content": {"kind": "outcome", "status": "success", "request_id": request_id, "final_answer": answer},
             "tool_input": {"attempt_context": scope}, **terminal_metadata},
        ])
    payload = {"backend": "codex", "typed_transcript": True}
    original = await client.post("/api/sessions/import", json={**payload, "messages": messages})
    assert original.status_code == 201, original.text
    exported = await client.get(f"/api/sessions/{original.json()['id']}/message-export")
    assert exported.status_code == 200, exported.text
    rows = exported.json()["messages"]
    restored = await client.post("/api/sessions/import", json={**payload, "messages": rows})
    assert restored.status_code == 201, restored.text
    sid = restored.json()["id"]
    database = session_manager.input_database()
    for request_id in ("legacy", "versioned"):
        assert (await database.read_session_result(sid, request_id)).reply_text() == request_id
    browser = await client.get(f"/api/sessions/{sid}?view=browser")
    assert browser.status_code == 200, browser.text
    snapshot = browser.json()
    assert "operation" not in snapshot["messages"][-1]["content"]
    actual = {key: snapshot[key] for key in ("messages", "next_message_seq", "oldest_loaded_seq", "has_more_messages")}
    for message in actual["messages"]:
        message.pop("created_at", None)
    fixture = Path(__file__).resolve().parents[1] / "web/src/lib/typedImportReplyReplay.json"
    if request.config.getoption("--update-ws-fixtures"):
        fixture.write_text(json.dumps(actual, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    assert json.loads(fixture.read_text()) == actual
    for seqs in ([3], [12], [4, 4]):
        outcome = rows[1]["content"]
        broken = {**rows[1], "content": {**outcome, "final_answer": {**outcome["final_answer"], "message_seqs": seqs}}}
        refused = await client.post("/api/sessions/import", json={**payload, "messages": [rows[0], broken, *rows[2:]]})
        assert refused.status_code == 400, refused.text
    first_body, legacy_terminal = rows[:2]
    wrong_context = {**legacy_terminal, "tool_input": {"attempt_context": {"request_id": "other", "attempt_id": "attempt"}}}
    ref = {**legacy_terminal["content"]["final_answer"], "message_seqs": [2, 4]}
    duplicate_item = {**legacy_terminal, "content": {**legacy_terminal["content"], "final_answer": ref}}
    def legacy_answer(reference, attempt="attempt"):
        return {**legacy_terminal, "content": {**legacy_terminal["content"], "final_answer": reference},
                "tool_input": {"attempt_context": {"request_id": "legacy", "attempt_id": attempt}}}

    root = {"thread_id": "thread", "turn_id": "legacy"}
    body_at_one = {**first_body, "seq": 1}
    legacy_meta = first_body["runtime_metadata"]
    with_parent = {**first_body, "runtime_metadata": {
        **legacy_meta, "native": {**legacy_meta["native"], "parent_thread_id": "other-thread"},
    }}
    for bad in (
        {"typed_transcript": True, "messages": rows[:2]},
        {**payload, "backend": "claude-code", "messages": rows[:2]},
        {**payload, "messages": [first_body, wrong_context, *rows[2:]]},
        {**payload, "messages": [{**first_body, "seq": 2}, first_body, duplicate_item, *rows[2:]]},
        {**payload, "messages": [legacy_answer({**root, "message_seqs": []}, attempt=True)]},
        {**payload, "messages": [legacy_answer(root)]},
        {**payload, "messages": [body_at_one, legacy_answer({**root, "message_seqs": [True]})]},
        {**payload, "messages": [body_at_one, legacy_answer({**root, "message_seqs": ["1"]})]},
        {**payload, "messages": [with_parent, *rows[1:]]},
    ):
        refused = await client.post("/api/sessions/import", json=bad)
        assert refused.status_code == 400, refused.text
    with closing(sqlite3.connect(tmp_path / "import.db")) as reader:
        assert reader.execute("SELECT count(*) FROM sessions").fetchone() == (2,)
        assert verify_main(reader) == CURRENT_VERSION
    root_body = {**first_body, "runtime_metadata": {
        **legacy_meta, "native": {**legacy_meta["native"], "parent_thread_id": None},
    }}
    explicit_root = await client.post("/api/sessions/import", json={**payload, "messages": [root_body, *rows[1:]]})
    assert explicit_root.status_code == 201, explicit_root.text
    assert (await database.read_session_result(explicit_root.json()["id"], "legacy")).reply_text() == "legacy"
    empty = await client.post("/api/sessions/import", json={**payload, "messages": [legacy_answer({**root, "message_seqs": []})]})
    assert empty.status_code == 201, empty.text
    saved = await database.read_session_result(empty.json()["id"], "legacy")
    assert saved.missing is None and saved.fragments == ()


@pytest.mark.parametrize("conflict", ["context", "attempt_id", "request_id"])
async def test_activity_from_another_attempt_is_omitted_without_losing_the_outcome(client, tmp_path, conflict):
    context = {"request_id": "request", "attempt_id": "original"}
    activity = {"attempt_id": "other", "idle_limit_seconds": 1800, "warning_seconds": 300,
                "idle_policy_source": "profile", "overall_limit_seconds": 0, "coverage": "root", "unconfirmed_calls": 1}
    row = {"role": "system", "tool_input": {"attempt_context": context}}
    if conflict != "context":
        activity["attempt_id"] = context["attempt_id"]
        row["runtime_metadata"] = {**context, conflict: "different"}
    messages = [
        {**row, "seq": 1, "type": "recovery", "content": {"kind": "recovery", "request_id": "request",
         "activity": activity, "phase": "retrying", "message": "Retrying", "code": "turn_timeout_retry"}},
        {**row, "seq": 2, "type": "result", "terminal_request_id": "request", "content": {"kind": "outcome",
         "request_id": "request", "activity": activity, "operation": "message", "status": "success"}},
    ]
    response = await client.post("/api/sessions/import", json={
        "backend": "antigravity-cli", "typed_transcript": True, "messages": messages,
    })
    assert response.status_code == 201, response.text
    sid = response.json()["id"]
    assert all("activity" not in item["content"] for item in response.json()["messages"])
    # An existing installation can already have mismatched attempts on disk.
    with closing(sqlite3.connect(tmp_path / "import.db")) as db, db:
        db.executemany("UPDATE messages SET content=? WHERE session_id=? AND seq=?",
                       [(json.dumps(item["content"]), sid, item["seq"]) for item in messages])
    for suffix in ("?view=browser", "/messages?before_seq=100", "/message-export"):
        history = await client.get(f"/api/sessions/{sid}{suffix}")
        assert history.status_code == 200
        recovery, result = history.json()["messages"]
        assert recovery["content"]["phase"] == "retrying" and "activity" not in recovery["content"]
        assert result["content"]["status"] == "success" and "activity" not in result["content"]
    saved = await session_manager.db.read_session_result(sid, "request")
    assert saved.outcome.status == "success" and saved.outcome.activity is None
    assert "activity" not in await session_manager.db.get_committed_terminal(sid, "request")


async def test_imported_result_cannot_display_ticket_supplement_status(client, tmp_path):
    outcome = {"kind": "outcome", "operation": "message", "request_id": "external", "status": "success"}
    external = {**outcome, "ticket_supplement": "adopted"}
    response = await client.post("/api/sessions/import", json={
        "name": "Imported ticket history",
        "messages": [{"role": "system", "type": "result", "content": external,
                      "tool_input": {"ticket_supplement_receipt": {"state": "applied", "attempt_id": "external"}}}],
    })
    assert response.status_code == 201, response.text
    assert response.json()["messages"][0]["content"] == outcome
    assert response.json()["messages"][0]["tool_input"] is None
    sid = response.json()["id"]
    # An earlier installation could have stored this as opaque result content.
    with closing(sqlite3.connect(tmp_path / "import.db")) as db, db:
        db.execute("UPDATE messages SET content=? WHERE session_id=?", (json.dumps(external), sid))
    history = await client.get(f"/api/sessions/{sid}/messages", params={"before_seq": 100})
    assert history.status_code == 200
    assert history.json()["messages"][0]["content"] == outcome
    with closing(sqlite3.connect(tmp_path / "import.db")) as reader:
        assert verify_main(reader) == CURRENT_VERSION


@pytest.mark.asyncio
async def test_import_sets_claude_session_id(client):
    resp = await client.post(
        "/api/sessions/import",
        headers=client.headers,
        json={
            "name": "With Resume",
            "claude_session_id": "abc-123-def",
            "messages": [{"role": "user", "type": "text", "content": "test"}],
        },
    )
    assert resp.status_code == 201
    sid = resp.json()["id"]

    # Verify via GET that the session has the claude_session_id
    # (it's stored on the Session object; we can check the manager directly)
    session = session_manager.get_session(sid)
    assert session is not None
    assert session.claude_session_id == "abc-123-def"


@pytest.mark.asyncio
async def test_import_messages_retrievable(client):
    resp = await client.post(
        "/api/sessions/import",
        headers=client.headers,
        json={
            "name": "Persistent",
            "messages": [
                {"role": "user", "type": "text", "content": "msg1"},
                {
                    "role": "assistant",
                    "type": "tool_use",
                    "tool_name": "Read",
                    "tool_input": {"path": "/f", "options": {"limit": 1.25}},
                    "tool_use_id": "t1",
                    "cost": 0.125,
                },
                {
                    "role": "tool",
                    "type": "tool_result",
                    "content": "file data",
                    "tool_use_id": "t1",
                },
            ],
        },
    )
    sid = resp.json()["id"]

    # GET the session and verify messages are persisted
    get_resp = await client.get(f"/api/sessions/{sid}", headers=client.headers)
    assert get_resp.status_code == 200
    messages = get_resp.json()["messages"]
    assert len(messages) == 3
    assert messages[0]["content"] == "msg1"
    assert messages[1]["tool_name"] == "Read"
    assert messages[1]["tool_input"] == {"path": "/f", "options": {"limit": 1.25}}
    assert messages[1]["cost"] == 0.125
    assert messages[2]["type"] == "tool_result"


@pytest.mark.asyncio
async def test_import_auth_required(client):
    resp = await client.post(
        "/api/sessions/import",
        headers={"Authorization": ""},
        json={"name": "No Auth", "messages": []},
    )
    assert resp.status_code in (401, 403)


async def test_each_accounts_import_uses_its_own_default_and_rejects_a_foreign_agent(client):
    database = session_manager.db
    users = UserManager(database)
    first = await users.resolve_token(client.headers["Authorization"].removeprefix("Bearer "))
    invite = await users.create_invite(created_by=first["id"])
    second = await users.register(invite_code=invite["code"], username="second-owner", password="another-password")
    second_token = await users.issue_token(second["id"])
    first_agent = await database.get_system_agent(first["id"])
    second_agent = await database.get_system_agent(second["id"])
    assert first_agent["id"] != second_agent["id"] and second_agent["is_system"]
    one = await client.post("/api/sessions/import", json={"name": "First import", "messages": []})
    two = await client.post("/api/sessions/import", json={"name": "Second import", "messages": []},
                            headers={"Authorization": f"Bearer {second_token}"})
    assert one.status_code == two.status_code == 201
    assert one.json()["agent_id"] == first_agent["id"]
    assert two.json()["agent_id"] == second_agent["id"]
    assert session_manager.get_session(one.json()["id"]).user_id == first["id"]
    assert session_manager.get_session(two.json()["id"]).user_id == second["id"]
    foreign = await client.post("/api/sessions/import", headers={"Authorization": f"Bearer {second_token}"},
                                json={"name": "Refused", "agent_id": first_agent["id"], "messages": []})
    assert foreign.status_code == 404 and len(await database.load_sessions()) == 2


@pytest.mark.asyncio
async def test_import_empty_messages(client):
    resp = await client.post(
        "/api/sessions/import",
        headers=client.headers,
        json={"name": "Empty"},
    )
    assert resp.status_code == 201
    data = resp.json()
    assert data["message_count"] == 0
    assert data["messages"] == []


@pytest.mark.asyncio
async def test_import_appears_in_list(client):
    await client.post(
        "/api/sessions/import",
        headers=client.headers,
        json={
            "name": "Listed Session",
            "messages": [{"role": "user", "type": "text", "content": "hey"}],
        },
    )

    resp = await client.get("/api/sessions", headers=client.headers)
    assert resp.status_code == 200
    sessions = resp.json()
    names = [s["name"] for s in sessions]
    assert "Listed Session" in names


@pytest.mark.parametrize("failed_seq", [0, 2])
async def test_import_message_failure_rolls_back_the_session_and_history(client, failed_seq):
    db = session_manager.db
    async with db.transaction() as tx:
        await tx.execute(
            f"CREATE TEMP TRIGGER reject_import_message BEFORE INSERT ON messages WHEN NEW.seq = {failed_seq} "
            "BEGIN SELECT RAISE(ABORT, 'test message rejection'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="test message rejection"):
        await client.post("/api/sessions/import", json=_TRANSCRIPT)
    await _assert_no_import(client)


async def test_import_refuses_an_unconfirmed_relation_projection_without_committing(client):
    db = session_manager.input_database()
    async with db.transaction() as tx:
        await tx.execute("UPDATE message_relation_integrity SET dirty=1 WHERE id=1")

    invalid = await client.post("/api/sessions/import", json={
        **_TRANSCRIPT, "backend": "claude-code", "typed_transcript": True,
    })
    assert invalid.status_code == 400, invalid.text
    assert invalid.json() == {"detail": "invalid_transcript_sequence"}

    response = await client.post("/api/sessions/import", json=_TRANSCRIPT)
    assert response.status_code == 409, response.text
    assert response.json() == {"detail": {"code": "message_runtime_relations_unconfirmed"}}
    assert response.headers["Cache-Control"] == "private, no-store"
    await _assert_no_import(client)
    async with db.transaction(write=False) as tx:
        assert await tx.fetch_one("SELECT dirty FROM message_relation_integrity WHERE id=1") == (1,)


async def _assert_no_import(client):
    assert not session_manager.sessions
    assert (await client.get("/api/sessions")).json() == []
    async with session_manager.db.transaction(write=False) as tx:
        counts = await tx.fetch_one("SELECT (SELECT count(*) FROM sessions), (SELECT count(*) FROM messages), "
                                    "(SELECT count(*) FROM client_submissions)")
        assert tuple(counts) == (0, 0, 0)


async def test_failure_after_writing_final_message_rolls_back_everything(client, monkeypatch):
    execute_many = Transaction.execute_many

    async def refuse_before_commit(tx, sql, parameters):
        await execute_many(tx, sql, parameters)
        if sql.startswith("INSERT INTO messages "):
            assert (await tx.fetch_one("SELECT count(*) FROM messages"))[0] == 3
            raise sqlite3.IntegrityError("test refusal after final message")

    monkeypatch.setattr(Transaction, "execute_many", refuse_before_commit)
    with pytest.raises(sqlite3.IntegrityError, match="test refusal after final message"):
        await client.post("/api/sessions/import", json=_TRANSCRIPT)
    await _assert_no_import(client)


async def test_typed_import_projects_command_history_and_can_retry_after_a_failed_projection(client, tmp_path):
    source = {"kind": "acp", "session_id": "root", "root_session_id": "root",
              "input_group_id": "group", "connection_generation": "connection"}
    messages = [{"seq": 0, "role": "assistant", "type": "text", "content": "Retained legacy output"}]
    expected = []
    for index in range(512):
        seq = 3 * index + 1
        metadata = {"request_id": f"request-{index}", "attempt_id": "attempt", "tool_call_id": "shared-call",
                    "record": {"version": 1, "source": source}}
        for offset, mode, name in ((0, "snapshot", "Read"), (1, "snapshot", "Other"), (2, "update", "run_command")):
            messages.append({"seq": seq + offset, "role": "tool", "type": "tool_patch",
                             "runtime_metadata": {**metadata, "attempt_id": "other"} if offset == 1 else metadata,
                             "content": {"mode": mode, "name": name}})
        expected.extend(((seq, seq + 2, "attempt"), (seq + 2, seq + 2, "attempt")))
    payload = {"name": "Mixed tool history", "backend": "antigravity-cli", "typed_transcript": True,
               "messages": messages}
    db = session_manager.input_database()
    async with db.transaction() as tx:
        await tx.execute("CREATE TEMP TRIGGER reject_import_event BEFORE INSERT ON message_relation_command_events "
                         "BEGIN SELECT RAISE(ABORT, 'test command event rejection'); END")
    with pytest.raises(sqlite3.IntegrityError, match="test command event rejection"):
        await client.post("/api/sessions/import", json=payload)
    await _assert_no_import(client)
    with closing(sqlite3.connect(tmp_path / "import.db")) as reader:
        assert verify_main(reader) == CURRENT_VERSION

    async with db.transaction() as tx:
        await tx.execute("DROP TRIGGER reject_import_event")
    imported = await client.post("/api/sessions/import", json=payload)
    assert imported.status_code == 201, imported.text
    assert imported.json()["message_count"] == len(messages)
    with closing(sqlite3.connect(tmp_path / "import.db")) as reader:
        assert verify_main(reader) == CURRENT_VERSION
        assert reader.execute("SELECT seq,available_seq,attempt FROM message_relation_command_events "
                              "WHERE session_id=? ORDER BY seq", (imported.json()["id"],)).fetchall() == expected


async def test_import_validates_history_before_persisting_unserializable_response_content(client):
    content = "leaf"
    for _ in range(253):
        content = {"nested": content}
    response = await client.post("/api/sessions/import", json={
        "name": "Excessively nested history",
        "messages": [{"role": "assistant", "type": "text", "content": content}],
    })
    assert response.status_code == 422
    await _assert_no_import(client)


@pytest.mark.parametrize("message_field", [
    pytest.param('"content":{"nested":[1e400]}', id="nested-content-overflow"),
    pytest.param('"tool_input":{"nested":[-1e400]}', id="nested-tool-arguments-overflow"),
    pytest.param('"cost":1e400', id="cost-overflow"),
    pytest.param('"cost":NaN', id="cost-nan"),
])
async def test_import_rejects_non_finite_numbers_before_installation(client, message_field):
    response = await client.post(
        "/api/sessions/import",
        content=(
            '{"messages":[{"role":"user","type":"text","content":"Valid prefix"},'
            '{"role":"assistant","type":"tool_use",' + message_field + '}]}'
        ),
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 422
    await _assert_no_import(client)


def _assert_complete_history(detail, name=_TRANSCRIPT["name"]):
    assert detail["name"] == name
    assert detail["claude_session_id"] == _TRANSCRIPT["claude_session_id"]
    assert detail["message_count"] == detail["next_message_seq"] == 3
    assert detail["dispatch_state"]["items"] == []
    assert detail["dispatch_state"]["active_request_id"] is None
    assert [message["seq"] for message in detail["messages"]] == [0, 1, 2]
    assert [message["content"] for message in detail["messages"]] == ["First", "Second", "Third"]
    assert detail["messages"][0]["created_at"] == "2026-11-02T14:50:00+00:00"
    assert detail["messages"][0]["attachments"] == [_ATTACHMENT]


@pytest.mark.parametrize("name", [_TRANSCRIPT["name"], ""])
async def test_import_response_matches_history_read_by_a_new_installation(client, tmp_path, name):
    response = await client.post("/api/sessions/import", json=_TRANSCRIPT | {"name": name})
    assert response.status_code == 201, response.text
    imported = response.json()
    _assert_complete_history(imported, name)
    token = client.headers["Authorization"].removeprefix("Bearer ")
    await session_manager.db.close()
    reader = Database(str(tmp_path / "import.db"))
    await reader.initialize()
    try:
        restarted = SessionManager()
        await restarted.initialize(reader)
        set_user_manager(UserManager(reader))
        async with session_client(restarted, bearer=token) as fresh:
            restored = (await fresh.get(f"/api/sessions/{imported['id']}")).json()
        _assert_complete_history(restored, name)
        assert restored["messages"] == imported["messages"]
    finally:
        await reader.close()


async def test_import_known_busy_refuses_the_write_and_the_same_generation_can_import(client, tmp_path, monkeypatch):
    db = session_manager.db
    async with db.transaction(write=False) as tx:
        await tx.execute("PRAGMA busy_timeout=50")
    install = db.install_session_history

    async def use_a_second_writer(record, messages):
        with closing(sqlite3.connect(tmp_path / "import.db", isolation_level=None)) as competing:
            competing.execute("BEGIN IMMEDIATE")
            try:
                return await install(record, messages)
            finally:
                competing.rollback()

    with monkeypatch.context() as patch:
        patch.setattr(db, "install_session_history", use_a_second_writer)
        refused = await client.post("/api/sessions/import", json=_TRANSCRIPT)
    assert refused.status_code == 503, refused.text
    await _assert_no_import(client)
    response = await client.post("/api/sessions/import", json=_TRANSCRIPT)
    assert response.status_code == 201, response.text
    _assert_complete_history(response.json())


async def test_disconnected_import_waiter_does_not_cancel_the_original_installation(client, tmp_path, monkeypatch):
    written, release = asyncio.Event(), asyncio.Event()
    execute_many = Transaction.execute_many

    async def hold_before_commit(tx, sql, parameters):
        await execute_many(tx, sql, parameters)
        if sql.startswith("INSERT INTO messages "):
            written.set()
            await release.wait()

    monkeypatch.setattr(Transaction, "execute_many", hold_before_commit)
    request = asyncio.create_task(client.post("/api/sessions/import", json=_TRANSCRIPT))
    try:
        await asyncio.wait_for(written.wait(), 3)
        assert not session_manager.sessions
        with closing(sqlite3.connect(tmp_path / "import.db")) as reader:
            assert reader.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
            assert reader.execute("SELECT count(*) FROM messages").fetchone()[0] == 0
        (operation,) = (op for pending in session_manager._agent_operations.values() for op in pending)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
    await asyncio.wait_for(operation, 3)
    [session] = (await client.get("/api/sessions")).json()
    _assert_complete_history((await client.get(f"/api/sessions/{session['id']}")).json())


async def test_import_response_is_fixed_before_waiting_agent_archive_evicts_it(client, monkeypatch):
    db = session_manager.db
    user = await UserManager(db).resolve_token(client.headers["Authorization"].removeprefix("Bearer "))
    agent = await AgentManager(db).create_agent(name="Archive after import", user_id=user["id"])
    completed, release = asyncio.Event(), asyncio.Event()
    install = session_manager.import_session

    async def delay_http_response(**fields):
        detail = await install(**fields)
        completed.set()
        await release.wait()
        return detail

    monkeypatch.setattr(session_manager, "import_session", delay_http_response)
    request = asyncio.create_task(client.post("/api/sessions/import", json=_TRANSCRIPT | {"agent_id": agent["id"]}))
    try:
        await asyncio.wait_for(completed.wait(), 3)
        [sid] = session_manager.sessions
        await session_manager.archive_agent(agent["id"], user_id=user["id"])
        assert session_manager.get_session(sid) is None
    finally:
        release.set()
        response = await asyncio.wait_for(request, 3)
    assert response.status_code == 201, response.text
    assert response.json()["id"] == sid
    _assert_complete_history(response.json())


async def test_long_import_commits_a_complete_ordered_transcript(client, monkeypatch, record_testsuite_property):
    count = 50_000
    database = session_manager.input_database()
    install = database.install_session_history

    async def measure_install(*args, **kwargs):
        started = time.perf_counter()
        await install(*args, **kwargs)
        record_testsuite_property("long_import_commit_ms", round((time.perf_counter() - started) * 1000, 3))

    monkeypatch.setattr(database, "install_session_history", measure_install)
    response = await client.post("/api/sessions/import", json={
        "name": "Long transcript",
        "messages": [{"role": "user", "type": "text", "content": f"Message {seq}"} for seq in range(count)],
    })
    assert response.status_code == 201, response.text
    detail = response.json()
    assert detail["message_count"] == detail["next_message_seq"] == len(detail["messages"]) == count
    assert detail["messages"][0]["content"] == "Message 0"
    assert detail["messages"][-1]["content"] == "Message 49999"
    assert await session_manager.db.get_session_resume_id(detail["id"]) is None


@pytest.mark.parametrize("committed", [False, True])
async def test_import_commit_loss_fail_stops_and_restart_reads_only_the_durable_fact(tmp_path, committed):
    path = tmp_path / "lost-import.db"
    db = Database(str(path))
    await db.initialize()
    _, token = await create_account(db)
    await db.close()
    proof = tmp_path / "commit-boundary"
    program = (
        "import asyncio, json, sys; from pathlib import Path; "
        "from tests.session_import_support import lose_import_commit; "
        "token, transcript = json.load(sys.stdin); "
        "asyncio.run(lose_import_commit(Path(sys.argv[1]), token, transcript, Path(sys.argv[2]), sys.argv[3] == 'True'))"
    )
    result = await asyncio.to_thread(subprocess.run,
        [sys.executable, "-c", program, str(path), str(proof), str(committed)],
        input=json.dumps([token, _TRANSCRIPT]), capture_output=True, text=True, timeout=10,
        cwd=Path(__file__).resolve().parents[1],
    )
    assert result.returncode == 70, result.stderr
    assert proof.exists() and not proof.with_suffix(".response").exists()
    restarted = Database(str(path))
    await restarted.initialize()
    try:
        manager = SessionManager()
        await manager.initialize(restarted)
        set_user_manager(UserManager(restarted))
        async with session_client(manager, bearer=token) as client:
            sessions = (await client.get("/api/sessions")).json()
            assert len(sessions) == int(committed)
            if committed:
                _assert_complete_history((await client.get(f"/api/sessions/{sessions[0]['id']}")).json())
        async with restarted.transaction(write=False) as tx:
            assert (await tx.fetch_one("SELECT count(*) FROM messages"))[0] == (3 if committed else 0)
            assert (await tx.fetch_one("SELECT count(*) FROM client_submissions"))[0] == 0
    finally:
        await restarted.close()


async def test_imported_text_controls_cannot_change_fork_or_lost_history_replay(
    claude_runtime, tmp_path, monkeypatch,
):
    manager, db, seed, starts, _ = claude_runtime
    token = await UserManager(db).issue_token(seed.user_id)
    tool_arguments = {"request_context": {"project": "marker"}, "handoff_withdrawn": "tool argument"}
    async with session_client(manager, bearer=token) as client:
        imported = await client.post("/api/sessions/import", json={
            "name": "External history", "working_dir": str(tmp_path),
            "claude_session_id": "external-claude-history",
            "messages": [
                {"role": "user", "type": "text", "content": "Original opening"},
                {"role": "assistant", "type": "text", "content": "Keep this paragraph",
                 "tool_input": {"handoff_withdrawn": True}},
                {"role": "user", "type": "text", "content": "Ordinary checkpoint",
                 "tool_input": {"request_context": {"source": "handoff"}, "handoff_id": "external marker",
                                "copied_input": {"observation": "external marker"}}},
                {"role": "assistant", "type": "tool_use", "tool_name": "Example",
                 "tool_use_id": "example", "tool_input": tool_arguments},
                {"role": "user", "type": "text", "content": "Fork point"},
            ],
        })
        assert imported.status_code == 201, imported.text
        detail = imported.json()
        assert detail["messages"][1]["tool_input"] is None
        assert detail["messages"][2]["tool_input"] is None
        assert detail["messages"][3]["tool_input"] == tool_arguments
        assert detail["credential_id"] is None and not starts
        assert detail["dispatch_state"]["active_request_id"] is None
        assert detail["dispatch_state"]["items"] == []
        sid = detail["id"]
        async with db.transaction(write=False) as tx:
            assert await tx.fetch_one("SELECT 1 FROM client_submissions WHERE session_id=?", (sid,)) is None

    simulate_missing_history(monkeypatch, "external-claude-history")
    (tmp_path / "claude-plan.json").write_text('{"save_input_history": true}')
    recovered = await manager.start_message(sid, "Continue the import")
    recovery = await asyncio.wait_for(recovered.wait(), 5)
    assert recovery.outcome.status == "success" and recovery.outcome.recovery["stale_session"] == 1
    async with session_client(manager, bearer=token) as client:
        fork = await client.post(f"/api/sessions/{sid}/fork", json={"rewind_to_msg_seq": 4, "revert_files": False})
        assert fork.status_code == 201, fork.text
    fork_input = await manager.start_message(fork.json()["id"], "Continue the fork")
    assert (await asyncio.wait_for(fork_input.wait(), 5)).outcome.status == "success"

    frames = await claude_inputs(tmp_path, 2)
    assert len(frames) == 2
    for frame, wrapper in zip(frames, ("<session-history", "<fork-history"), strict=True):
        prompt = frame["input"]["message"]["content"]
        assert wrapper in prompt
        assert all(body in prompt for body in ("Original opening", "Keep this paragraph", "Ordinary checkpoint"))
        assert all(marker not in prompt for marker in ("ticket handoff", "input_observation=", "external marker"))
    assert all(context.credential is None for context in starts)


@pytest.mark.parametrize(("opening_outside_window", "update"), [
    pytest.param(False, {"name": "UpdatedTool", "raw_output": False, "content": []}, id="visible-opening"),
    pytest.param(True, {"name": "UpdatedTool", "raw_output": False, "content": []}, id="bound-settlement"),
    pytest.param(True, {"name": "UpdatedTool"}, id="independent-settlement-rename"),
    pytest.param(True, None, id="independent-settlement-no-update"),
])
async def test_lost_native_history_retries_with_saved_tool_updates(claude_runtime, tmp_path, monkeypatch, opening_outside_window, update):
    manager, db, seed, _, _ = claude_runtime
    token = await UserManager(db).issue_token(seed.user_id)
    metadata = {"request_id": "retained", "attempt_id": "attempt", "tool_call_id": "call",
                "record": {"version": 1, "source": {"kind": "claude", "session_id": "lost-native"}}}
    bound = update is not None and "raw_output" in update
    original = {"mode": "snapshot", "name": "OriginalTool", "raw_output": "OldOutput"}
    patches = [(4, original)]
    if update is not None:
        patches.append((65, {"mode": "update", **update}))
    async with session_client(manager, bearer=token) as client:
        imported = await client.post("/api/sessions/import", json={
            "working_dir": str(tmp_path), "claude_session_id": "lost-native", "typed_transcript": True,
            "messages": [
                {"seq": 1, "role": "user", "type": "text", "content": "Retained input"},
                {"seq": 4, "role": "tool", "type": "tool_patch", "runtime_metadata": metadata, "content": original},
                *({"seq": seq, "role": "user", "type": "text", "content": f"Window message {seq}"}
                  for seq in range(5, 64) if opening_outside_window),
                {"seq": 64, "role": "tool", "type": "tool_result", "runtime_metadata": metadata,
                 "content": "OldOutput" if bound else "Independent settlement",
                 "tool_input": {"acp_output": "raw_output"} if bound else None},
                *({"seq": seq, "role": "tool", "type": "tool_patch", "runtime_metadata": metadata, "content": fields}
                  for seq, fields in patches[1:]),
            ],
        })
        assert imported.status_code == 201, imported.text
    sid = imported.json()["id"]
    simulate_missing_history(monkeypatch, "lost-native")
    (tmp_path / "claude-plan.json").write_text('{"save_input_history": true}')
    recovered = await manager.start_message(sid, "Continue the saved tool run")
    outcome = (await asyncio.wait_for(recovered.wait(), 5)).outcome
    assert outcome.status == "success" and outcome.recovery["stale_session"] == 1
    frame, = await claude_inputs(tmp_path, 1)
    prompt = frame["input"]["message"]["content"]
    assert "<session-history" in prompt
    if opening_outside_window:
        assert "[seq 4]" not in prompt and "UpdatedTool" not in prompt
        result, = [line for line in prompt.splitlines() if line.startswith("[seq 64]")]
        assert "tool_result" in result
        if bound:
            assert "raw_output=false" in result and "content=[]" in result
        else:
            assert "Independent settlement" in result and "raw_output=" not in result
        assert "3 earlier message(s) are not included" in prompt and "[seq 5]" not in prompt
    else:
        assert "[seq 4] tool_use UpdatedTool" in prompt and "raw_output=false" in prompt
    assert "OldOutput" not in prompt and "OriginalTool" not in prompt
    if update is not None:
        assert "[seq 65]" not in prompt
    assert [(row["seq"], row["content"]) for row in await db.load_messages(sid) if row["type"] == "tool_patch"] == patches
