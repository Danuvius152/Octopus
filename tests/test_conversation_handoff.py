"""Evidence-backed conversation handoff through the public product paths."""

import asyncio
import json

import pytest
from websockets.asyncio.client import connect

from server.conversation_handoff import ConversationHandoffChanged
from server.db.transaction import (
    OptionalReadBudgetExceeded,
    Transaction,
    TransactionCursor,
)
from server.harness.run import HarnessRun
from server.routers.sessions import (
    get_handoff_draft,
    get_session,
    get_submission_status,
)
from server.sessions.client_submissions import submit_client_message
from server.sessions.owner_runtime import OwnerRuntime
from server.submission_models import CodexNativeInputEvidence
from tests.accounts import create_account
from tests.agy_acp_support import (
    BACKEND,
    _conversation,
    _events,
    _send,
    _stop,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer
from tests.native_app_server import native_runtime as native_runtime
from tests.native_app_server import wire_frames
from tests.session_runtime import wait_dispatch_idle


@pytest.mark.parametrize("agent_route", [False, True])
async def test_replaced_directory_invalidates_preview_before_creation(acp_installation, agent_route):
    boot, _, work, agent = acp_installation
    async with boot() as (client, _):
        original = await _conversation(client, work, agent)
        url = f"/api/sessions/{original}/handoff-draft"
        draft = (await client.get(url)).json()
        work.rename(work.with_name("old"))
        work.mkdir()
        path = f"/api/agents/{agent}/sessions" if agent_route else "/api/sessions"
        owner = {} if agent_route else {"agent_id": agent}
        response = await client.post(path, json={
            **owner, "backend": BACKEND, "working_dir": str(work), "handoff_source": draft["source"],
        })
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "handoff_source_changed"
        assert (await client.get(url)).json()["source"] != draft["source"]


async def test_handoff_directory_revoked_before_creation_requires_new_authority(acp_installation):
    boot, db, work, agent = acp_installation
    async with boot() as (client, _):
        original = await _conversation(client, work, agent)
        url = f"/api/sessions/{original}/handoff-draft"
        draft = (await client.get(url)).json()
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE users SET extra_roots='[]' WHERE id=(SELECT user_id FROM sessions WHERE id=?)",
                             (original,))
        creation = await client.post("/api/sessions", json={
            "agent_id": agent, "backend": BACKEND, "working_dir": str(work), "handoff_source": draft["source"],
        })
        for response in (await client.get(url), creation):
            assert response.status_code == 409, response.text
            assert response.json()["detail"]["code"] == "handoff_authority_changed"


@pytest.mark.parametrize("inherited", [False, True])
async def test_revoked_opening_credential_keeps_the_prefill_before_admission(native_runtime, tmp_path, inherited):
    manager, db, original, *_ = native_runtime
    user = original.user_id
    await db.save_credential("login", "codex", "Test login", "oauth", "", "now", user_id=user)
    draft = await get_handoff_draft(manager, original.id, user_id=user, request_id=None, attempt_id=None)
    if inherited:
        await db.update_agent(original.agent_id, credential_id="login")
    target = await manager.create_session(original.agent_id, "Target", str(tmp_path), backend="codex",
                                          credential_id=None if inherited else "login", handoff_source=draft.source)
    await db.update_credential("login", needs_reconnect=True)
    refused = await submit_client_message(manager, target.id, "My edits", [], "opening", wiki_mode=None,
                                          handoff_source=draft.source)
    assert not refused["accepted"] and refused["code"] == "handoff_authority_changed"
    assert await db.get_client_submission(target.id, "opening") is None
    detail = await get_session(manager, target.id, user_id=user)
    assert detail.handoff_source == draft.source and detail.fork_prefilled_prompt == draft.prompt
    assert not wire_frames(tmp_path)


@pytest.mark.parametrize("phase", ["admission", "write"])
@pytest.mark.parametrize("change", ["directory", "goal", "duplicate"])
async def test_codex_opening_requires_the_reviewed_source(native_runtime, tmp_path, monkeypatch, phase, change):
    manager, _, session, *_ = native_runtime
    work = tmp_path / "work"
    work.mkdir()
    original = await manager.create_session(session.agent_id, "Source", str(work), backend="codex")
    await (await manager.start_message(original.id, "Original goal")).wait()
    await wait_dispatch_idle(manager, original.id)
    await manager.stop_all_held_processes()
    user = original.user_id
    draft = await get_handoff_draft(manager, original.id, user_id=user, request_id=None, attempt_id=None)
    assert draft.source.request_id and draft.source.attempt_id
    target = await manager.create_session(session.agent_id, "Target", str(work), backend="codex",
                                          handoff_source=draft.source)
    edited = "Keep my revised goal"

    def starts():
        return [frame["params"]["clientUserMessageId"] for frame in wire_frames(tmp_path)
                if frame.get("method") == "turn/start"]

    original_fields = None

    async def replace_source():
        nonlocal original_fields
        if change == "directory":
            work.rename(tmp_path / "old")
            work.mkdir()
        elif change == "duplicate":
            async with manager.input_database().transaction(write=True) as tx:
                original_fields, = await tx.fetch_one("SELECT tool_input FROM messages WHERE session_id=? AND role='user'",
                                                      (original.id,))
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND role='user'",
                                 (original_fields[:-1] + ',"request_context":{"request_id":"another"}}', original.id))
        else:
            async with manager.input_database().transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET content=? WHERE session_id=? AND role='user'",
                                 (json.dumps("Replaced goal"), original.id))

    assert starts() == [draft.source.request_id]
    recovery = None
    if phase == "admission":
        await replace_source()
    else:
        bind = HarnessRun.bind_business_write

        def replace_before_guard(run, guard):
            async def swapped(write):
                await replace_source()
                await guard(write)

            bind(run, swapped if guard is not None else None)

        monkeypatch.setattr(HarnessRun, "bind_business_write", replace_before_guard)
    opening = await submit_client_message(manager, target.id, edited, [], "old", wiki_mode=None, handoff_source=draft.source)
    if phase == "admission":
        assert not opening["accepted"] and opening["code"] == "handoff_source_changed"
        assert await manager.input_database().get_client_submission(target.id, "old") is None
    else:
        assert opening["accepted"], opening
        await wait_dispatch_idle(manager, target.id)
        monkeypatch.setattr(HarnessRun, "bind_business_write", bind)
        saved = await get_submission_status(manager, target.id, "old", user_id=user)
        assert saved["request_id"] == opening["request_id"]
        assert saved["execution"]["state"] == "withdrawn"
        assert saved["execution"]["recoverable_input"] and saved["input"]["content"] == edited
        recovery = "old"
    assert starts() == [draft.source.request_id]
    assert (await get_session(manager, target.id, user_id=user)).handoff_source == draft.source
    if change == "duplicate":
        async with manager.input_database().transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=?,content=? WHERE session_id=? AND role='user'",
                             (original_fields, json.dumps("Restored goal"), original.id))
    fresh = await get_handoff_draft(manager, original.id, user_id=user, request_id=None, attempt_id=None)
    assert fresh.source.revision != draft.source.revision
    for _ in range(2):
        accepted = await submit_client_message(manager, target.id, edited, [], "reviewed", wiki_mode=None,
                                               recovery_of_client_id=recovery, handoff_source=fresh.source)
        assert accepted["accepted"], accepted
        await wait_dispatch_idle(manager, target.id)
    saved = await get_submission_status(manager, target.id, "reviewed", user_id=user)
    assert saved["execution"]["delivery_state"] == "confirmed"
    assert starts() == [draft.source.request_id, saved["request_id"]]
    assert (await get_session(manager, target.id, user_id=user)).handoff_source is None


@pytest.mark.parametrize("unrelated", [False, True])
async def test_legacy_acp_answer_without_native_receipts_remains_a_handoff_source(acp_installation, unrelated):
    boot, db, work, agent = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent)
        event = (await _turn(address, sid, "legacy", "Keep the original goal", match_request=True))[-1]
        request = event["request_id"]
        assert event["content"]["final_answer"]["source"]["kind"] == "acp"
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE client_submissions SET native_inputs='[]' WHERE session_id=? AND request_id=?",
                             (sid, request))
            if unrelated:
                await tx.execute(
                    "WITH RECURSIVE ids(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM ids WHERE n<4200) "
                    "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,execution_state) "
                    "SELECT ?,'unused-'||n,'unused','unused-'||n,'withdrawn' FROM ids", (sid,),
                )
        response = await client.get(f"/api/sessions/{sid}/handoff-draft", params={"request_id": request})
        assert response.status_code == 200, response.text
        draft = response.json()
        assert draft["source"]["attempt_id"] == event["attempt_id"]
        assert "Keep the original goal" in draft["prompt"] and "Saved outcome at" in draft["prompt"]
        created = await client.post("/api/sessions", json={
            "agent_id": agent, "backend": BACKEND, "working_dir": str(work), "handoff_source": draft["source"],
        })
        assert created.status_code == 201, created.text
        assert created.json()["fork_prefilled_prompt"] == draft["prompt"]


@pytest.mark.parametrize("agent_route", [False, True])
async def test_saved_source_prefills_a_fresh_conversation_without_sending(acp_installation, agent_route):
    boot, _, work, agent = acp_installation
    async with boot() as (client, address):
        original = await _conversation(client, work, agent)
        terminal = (await _turn(address, original, "original", "Keep the original goal"))[-1]
        url = f"/api/sessions/{original}/handoff-draft"
        snapshot = await client.get(url)
        assert snapshot.status_code == 200, snapshot.text
        draft = snapshot.json()
        assert draft == (await client.get(url)).json()
        assert draft["source"]["session_id"] == original
        assert draft["source"]["request_id"] == terminal["request_id"]
        assert draft["source"]["attempt_id"] == terminal["attempt_id"]
        assert draft["working_dir"] == str(work)
        assert "Keep the original goal" in draft["prompt"]
        assert f"/api/sessions/{original}/messages/" in draft["prompt"]
        assert "Capture boundary" in draft["prompt"]

        path = f"/api/agents/{agent}/sessions" if agent_route else "/api/sessions"
        owner = {} if agent_route else {"agent_id": agent}
        response = await client.post(path, json={
            **owner, "backend": BACKEND, "working_dir": str(work), "handoff_source": draft["source"],
        })
        assert response.status_code == 201, response.text
        target = response.json()
        assert target["fork_prefilled_prompt"] == draft["prompt"]
        assert target["handoff_source"] == draft["source"]
        restored = (await client.get(f"/api/sessions/{target['id']}?view=browser")).json()
        assert restored["handoff_source"] == draft["source"]
        assert restored["messages"] == []
        missing = (await client.post(f"/api/sessions/{target['id']}/submissions", json={
            "client_request_id": "missing-source", "content": "Missing source cannot open the handoff",
            "expected_backend": BACKEND,
        })).json()
        assert missing["accepted"] is False and missing["code"] == "handoff_source_changed"
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Keep the original goal"]


async def test_history_refresh_is_atomic_after_cancel_and_timeout(acp_installation, monkeypatch):
    boot, db, work, agent = acp_installation
    managers = []
    async with boot(managers.append) as (client, _):
        original = await _conversation(client, work, agent)
        endpoint = f"/api/sessions/{original}/handoff-draft"
        before = (await client.get(endpoint)).json()
        target = await _conversation(client, work, agent, handoff_source=before["source"])
        claim = {"kind": "antigravity_history_installation", "version": 1, "source_session_id": "origin",
                 "request_id": "new-unknown", "attempt_id": "a", "state": "unknown"}
        await db.append_message(session_id=original, seq=0, role="user", type="text", content="Saved",
                                tool_input={"acp_history_observation": claim})
        current = (await client.get(endpoint)).json()
        assert current["acp_history_unverified"] == ["new-unknown"]
        fetchmany = TransactionCursor.fetchmany
        stopped = []

        async def interrupt(cursor, size):
            rows = await fetchmany(cursor, size)
            if rows and "new-unknown" in str(rows[0]):
                close = cursor.close

                async def record_close():
                    await close()
                    stopped.append(True)

                cursor.close = record_close
                if not stopped:
                    raise asyncio.CancelledError()
                raise OptionalReadBudgetExceeded()
            return rows

        submit = f"/api/sessions/{target}/submissions"
        opening = {"content": "Keep my edits", "expected_backend": BACKEND, "handoff_source": current["source"]}
        with monkeypatch.context() as patch:
            patch.setattr(TransactionCursor, "fetchmany", interrupt)
            with pytest.raises(asyncio.CancelledError):
                await get_handoff_draft(managers[0], original, user_id=managers[0].get_session(original).user_id,
                                        request_id=None, attempt_id=None)
            refused = (await client.post(submit, json={**opening, "client_request_id": "partial"})).json()
            assert not refused["accepted"] and refused["code"] == "handoff_read_budget_exceeded"
            assert stopped == [True, True]
        assert await db.get_client_submission(target, "partial") is None
        saved = (await client.get(f"/api/sessions/{target}?view=browser")).json()
        assert saved["handoff_source"] == before["source"] and saved["fork_prefilled_prompt"] == before["prompt"]
        assert not _wire(work)
        assert (await client.post(submit, json={**opening, "client_request_id": "complete"})).json()["accepted"]
        await wait_dispatch_idle(managers[0], target)
        opened = (await client.get(f"/api/sessions/{target}?view=browser")).json()
        assert opened["handoff_source"] is None and opened["acp_history_unverified"] == ["new-unknown"]
    async with boot(previous_writers_retired=True) as (client, _):
        saved = (await client.get(f"/api/sessions/{target}?view=browser")).json()
        assert saved["acp_history_unverified"] == ["new-unknown"]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Keep my edits"]


async def test_handoff_history_must_remain_readable_until_first_write(acp_installation):
    boot, db, work, agent = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        original = await _conversation(client, work, agent)
        await db.append_message(session_id=original, seq=0, role="user", type="text", content="Saved", tool_input={})
        url = f"/api/sessions/{original}/handoff-draft"
        draft = (await client.get(url)).json()
        target = await _conversation(client, work, agent, handoff_source=draft["source"])
        path = f"/api/sessions/{target}/submissions"
        edited = "Keep this edit after the history read fails"
        (work / "hold-new-session").touch()
        try:
            receipt = (await client.post(path, json={
                "client_request_id": "first", "content": edited, "expected_backend": BACKEND,
                "handoff_source": draft["source"],
            })).json()
            assert receipt["accepted"], receipt
            async with asyncio.timeout(5):
                while not any(frame.get("waiting_for_new_session") for frame in _wire(work)):
                    await asyncio.sleep(.01)
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND seq=0",
                                 (json.dumps({"padding": "x" * (1024 * 1024)}), original))
            changed = (await client.get(url)).json()
            assert changed["source"] == draft["source"] and "The read budget was reached" in changed["prompt"]
        finally:
            (work / "release-new-session").touch()
        await _events(socket, lambda event: event.get("request_id") == receipt["request_id"]
                      and event["type"] == "result" and event.get("terminal"))
        assert not any(frame.get("prompt") == edited for frame in _wire(work))
        saved = (await client.get(path + "/first")).json()
        assert saved["execution"]["reason_code"] == "handoff_read_budget_exceeded"
        assert saved["execution"]["recoverable_input"] and saved["input"]["content"] == edited


async def test_ambiguous_goal_cannot_bind_another_requests_detail(acp_installation):
    boot, db, work, agent = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent)
        event = (await _turn(address, sid, "a", "Original"))[-1]
        base = f"/api/sessions/{sid}"
        raw = '{"request_context":{"request_id":"' + event["request_id"] + '","request_id":"b","source":"human"}}'
        async with db.transaction(write=True) as tx:
            seq, = await tx.fetch_one("SELECT seq FROM messages WHERE session_id=? AND role='user'", (sid,))
            await tx.execute("UPDATE messages SET tool_input=?,content=? WHERE session_id=? AND seq=?",
                             (raw, json.dumps("Other request"), sid, seq))
        detail = (await client.get(f"{base}/messages/{seq}")).json()
        assert detail["tool_input"]["request_context"]["request_id"] == "b"
        draft = (await client.get(f"{base}/handoff-draft")).json()
        assert "Other request" not in draft["prompt"] and "Handoff is blocked" in draft["prompt"]
        for path, owner in (("/api/sessions", {"agent_id": agent}), (f"/api/agents/{agent}/sessions", {})):
            blocked = await client.post(path, json={
                **owner, "backend": BACKEND, "working_dir": str(work), "handoff_source": draft["source"],
            })
            assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "handoff_source_changed"


@pytest.mark.parametrize("body", ["a" * 17000, "目标" * 3000], ids=["english", "chinese"])
async def test_handoff_selected_goal_survives_both_capture_limits(acp_installation, body):
    boot, db, work, agent = acp_installation
    early = "Earlier request 早期目标 " + body + " end of long goal"
    late = "Later request"
    async with boot() as (client, address):
        original = await _conversation(client, work, agent)
        first = (await _turn(address, original, "early", early, match_request=True))[-1]
        async with db.transaction(write=True) as tx:
            await tx.execute_many(
                "INSERT INTO messages(session_id,seq,role,type,content) VALUES (?,?,'system','text','\"padding\"')",
                [(original, seq) for seq in range(100, 164)],
            )
    async with boot(previous_writers_retired=True) as (client, address):
        last = (await _turn(address, original, "late", late, match_request=True))[-1]
        base = f"/api/sessions/{original}"
        for event, expected, other in ((first, early, late), (last, late, early)):
            params = {key: event[key] for key in ("request_id", "attempt_id")}
            response = await client.get(f"{base}/handoff-draft", params=params)
            assert response.status_code == 200, response.text
            draft = response.json()
            goal = draft["prompt"].split("## Goal", 1)[1].split("## Verified progress", 1)[0]
            assert expected[:80] in goal and other[:80] not in goal
            assert ("[excerpt]" in goal) == (expected == early)
            assert "end of long goal" not in goal
            link = goal.split("](", 1)[1].split(")", 1)[0]
            assert link.startswith(f"{base}/messages/")
            assert (await client.get(link)).json()["content"] == expected
            for path, owner in (("/api/sessions", {"agent_id": agent}), (f"/api/agents/{agent}/sessions", {})):
                created = await client.post(path, json={
                    **owner, "backend": BACKEND, "working_dir": str(work), "handoff_source": draft["source"],
                })
                assert created.status_code == 201, created.text
                assert created.json()["fork_prefilled_prompt"] == draft["prompt"]
        async with db.transaction(write=True) as tx:
            await tx.execute("DELETE FROM messages WHERE session_id=? AND role='user' AND seq<100", (original,))
        missing = (await client.get(f"{base}/handoff-draft", params={
            "request_id": first["request_id"], "attempt_id": first["attempt_id"],
        })).json()
        assert "Handoff is blocked" in missing["prompt"]
        assert "Nearby human context" in missing["prompt"]
        for path, owner in (("/api/sessions", {"agent_id": agent}), (f"/api/agents/{agent}/sessions", {})):
            blocked = await client.post(path, json={
                **owner, "backend": BACKEND, "working_dir": str(work), "handoff_source": missing["source"],
            })
            assert blocked.status_code == 409 and blocked.json()["detail"]["code"] == "handoff_source_changed"


async def test_draft_links_paired_file_evidence_and_does_not_repeat_the_current_file(acp_installation):
    boot, _, work, agent = acp_installation
    async with boot() as (client, address):
        original = await _conversation(client, work, agent)
        await _turn(address, original, "source", "fixture rewind files")
        response = await client.get(f"/api/sessions/{original}/handoff-draft")
        assert response.status_code == 200, response.text
        verified = response.json()["prompt"].split("## Recorded file evidence", 1)[1].split("## Unknown inputs", 1)[0]
        assert str(work / "strong.txt") in verified
        assert str(work / "human�.txt") not in verified
        assert f"/api/sessions/{original}/messages/" in verified
        for unproved in ["failed.txt", "cancelled.txt", "pending.txt", "conflict.txt", "reused.txt", "traversal.txt", "relative.txt"]:
            assert unproved not in verified


@pytest.mark.parametrize("expired", [False, True])
async def test_handoff_retirement_stops_reading_at_the_first_inconclusive_batch(native_runtime, monkeypatch, expired):
    manager, db, source, *_ = native_runtime
    async with db.transaction(write=True) as tx:
        await tx.execute_many(
            "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,execution_owner,"
            "execution_state,delivery_state,execution_generation) VALUES (?,?,'digest',?,?,'done','confirmed',?)",
            [(source.id, f"input-{i}", f"request-{i}", f"request-{i}", f"generation-{i}") for i in range(97)],
        )

    reads = []
    fetchmany = TransactionCursor.fetchmany

    async def read_batch(cursor, size):
        rows = await fetchmany(cursor, size)
        if rows and any(str(value).startswith("generation-") for value in rows[0]):
            reads.append(("batch", len(rows)))
            fetchall, close = cursor.fetchall, cursor.close

            async def drain():
                remaining = await fetchall()
                reads.append(("drain", len(remaining)))
                return remaining

            async def finish():
                await close()
                reads.append(("close", 0))

            monkeypatch.setattr(cursor, "fetchall", drain)
            monkeypatch.setattr(cursor, "close", finish)
            if expired:
                raise OptionalReadBudgetExceeded()
        return rows

    monkeypatch.setattr(TransactionCursor, "fetchmany", read_batch)
    draft = await get_handoff_draft(manager, source.id, user_id=source.user_id, request_id=None, attempt_id=None)
    warning = "read budget did not establish writer retirement" if expired else "lacks verified retirement"
    assert warning in draft.prompt
    assert reads == [("batch", 32), ("close", 0)]
    async with db.transaction(write=False) as tx:
        assert await tx.fetch_one("SELECT count(*) FROM client_submissions WHERE session_id=?", (source.id,)) == (97,)


async def test_long_history_cannot_attribute_a_reused_opening_to_a_late_result(acp_installation, monkeypatch):
    boot, db, work, agent = acp_installation
    async with boot() as (client, address):
        original = await _conversation(client, work, agent)
        await _turn(address, original, "source", "fixture rewind files")
        async with db.transaction(write=True) as tx:
            records = await tx.fetch_all(
                "SELECT role,type,runtime_metadata,content,tool_name,tool_input,tool_use_id,is_error "
                "FROM messages WHERE session_id=? AND tool_use_id LIKE '%:strong' "
                "AND type IN ('tool_use','tool_result') ORDER BY seq", (original,),
            )
            opening, result = records
            repeated = []
            for index in range(1_000):
                metadata = {**json.loads(opening[2]), "request_id": f"earlier-{index}", "attempt_id": f"attempt-{index}"}
                repeated.append((original, 100 + index, *opening[:2], json.dumps(metadata), *opening[3:]))
            repeated.extend((original, 1200 + index, "system", "text", None, '"Earlier text"', None, None, None, None)
                            for index in range(64))
            repeated.extend(((original, 1400, *opening), (original, 1401, *result)))
            await tx.execute_many(
                "INSERT INTO messages(session_id,seq,role,type,runtime_metadata,content,tool_name,tool_input,tool_use_id,is_error) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)", repeated,
            )

        endpoint = f"/api/sessions/{original}/handoff-draft"
        original_fetch = Transaction.fetch_all
        checked_groups = []

        async def inspect_scope(tx, sql, parameters=()):
            rows = await original_fetch(tx, sql, parameters)
            if sql.startswith("WITH captured("):
                checked_groups.extend(rows)
            return rows

        monkeypatch.setattr(Transaction, "fetch_all", inspect_scope)
        response = await client.get(endpoint)
        assert response.status_code == 200, response.text
        evidence = response.json()["prompt"]
        assert len(checked_groups) == 1 and checked_groups[0][3] == 2
        assert "Unpaired or ambiguous tool openings" in evidence
        assert "Earlier saved messages" in evidence
        verified = evidence.split("## Verified progress", 1)[1].split("## Unknown inputs", 1)[0]
        assert "fixture_edit" not in verified and "strong.txt" not in verified

        async def exceed_budget(tx, sql, parameters=()):
            if sql.startswith("WITH captured("):
                raise OptionalReadBudgetExceeded()
            return await original_fetch(tx, sql, parameters)

        monkeypatch.setattr(Transaction, "fetch_all", exceed_budget)
        incomplete = await client.get(endpoint)
        assert incomplete.status_code == 200, incomplete.text
        assert "The read budget was reached" in incomplete.json()["prompt"]
        assert "Unpaired or ambiguous tool openings" in incomplete.json()["prompt"]


@pytest.mark.parametrize("backend", ["claude-code", "codex"])
async def test_handoff_does_not_count_confirmed_inline_carrier_as_missing(native_runtime, backend):
    manager, db, original, *_ = native_runtime
    session = await manager.create_session(original.agent_id, "Inline", original.working_dir, backend=backend)
    for seq, request in enumerate(("carrier", "confirmed", "unknown")):
        await db.admit_client_submission(session.id, request, request, request,
            payload={"content": request, "attachment_ids": []}, receipt={"accepted": True})
        await db.claim_client_submission(session.id, request, owner="carrier", generation="test")
        await db.set_steer_delivery(session.id, request, confirmed=request != "unknown")
        await db.append_message(session_id=session.id, seq=seq, role="user", type="text", content=f"Goal of {request}",
                                tool_input={"request_context": {"request_id": request, "source": "human"}})
        if backend == "codex" and request != "carrier":
            evidence = CodexNativeInputEvidence(
                attempt_id="attempt", input_id=request, kind="steer", thread_id="thread",
                connection_generation="generation", target_turn_id="turn", rpc_id=request,
                state="accepted" if request == "confirmed" else "unknown",
                acceptance_source="steer_response" if request == "confirmed" else None,
                turn_id="turn" if request == "confirmed" else None,
            )
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE client_submissions SET native_inputs=? WHERE session_id=? AND request_id=?",
                                 (json.dumps([evidence.model_dump()]), session.id, request))
    outcome = {"kind": "outcome", "request_id": "carrier", "status": "success"}
    metadata = None
    if backend == "claude-code":
        record = {"version": 1, "source": {"kind": "claude", "session_id": "root"}}
        metadata = {"request_id": "carrier", "attempt_id": "attempt", "record": record}
        outcome["final_answer"] = {**record, "attempt_id": "attempt", "message_seqs": []}
    await db.record_terminal(session_id=session.id, request_id="carrier", seq=3, role="system", type="result",
        content=outcome, runtime_metadata=metadata, created_at="time",
        tool_input={"attempt_context": {"request_id": "carrier", "attempt_id": "attempt"}})
    assert (await db.read_session_result(session.id, "confirmed")).request_id == "carrier"
    draft = await get_handoff_draft(manager, session.id, user_id=session.user_id, request_id=None, attempt_id=None)
    assert "Request `confirmed`" not in draft.prompt
    assert "Request `unknown`" in draft.prompt and "delivery unknown" in draft.prompt
    for cutoff in (3, 2):
        sid = f"copy-{cutoff}"
        await db.create_fork_session(fork_id=sid, name="Copy", working_dir=session.working_dir, created_at="time",
            parent_id=session.id, backend=backend, agent_id=session.agent_id, user_id=session.user_id,
            credential_id=None, resume_id=None, fork_after_seq=cutoff)
        await db.finish_rewind_fork(sid, require_current_directory=lambda: None)
        assert (await db.read_session_result(sid, "confirmed")).missing == (None if cutoff == 3 else "terminal_missing")
        for request in ("confirmed", "unknown"):
            copied = await get_handoff_draft(manager, sid, user_id=session.user_id, request_id=request, attempt_id=None)
            assert f"Goal of {request}" in copied.prompt
            assert await db.get_submission_for_request(sid, request) is None
            if cutoff == 3 and request == "confirmed":
                reviewed = copied.source
                assert copied.source.attempt_id == "attempt"
                assert "Carrier request `carrier`" in copied.prompt and f"/api/sessions/{sid}/messages/3" in copied.prompt
                assert "success" in copied.prompt and "does not prove" in copied.prompt
                assert await get_handoff_draft(manager, sid, user_id=session.user_id,
                                               request_id=request, attempt_id="attempt") == copied
                await manager.create_session(session.agent_id, "Target", session.working_dir, backend=backend,
                                             handoff_source=copied.source)
            else:
                assert "no verified terminal" in copied.prompt and "success" not in copied.prompt
        if cutoff == 3:
            for origin in ("human", "schedule"):
                async with db.transaction(write=True) as tx:
                    await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.request_context.request_id','carrier',"
                                     "'$.request_context.source',?,"
                                     "'$.copied_input.source_session_id',?) WHERE session_id=? AND seq=0",
                                     (origin, session.id, sid))
                member = await get_handoff_draft(manager, sid, user_id=session.user_id, request_id="confirmed", attempt_id=None)
                assert "Goal of confirmed" in member.prompt and "success" in member.prompt
                owner = await get_handoff_draft(manager, sid, user_id=session.user_id, request_id="carrier", attempt_id=None)
                assert ("Goal of carrier" in owner.prompt) == (origin == "human")
                assert "success" in owner.prompt
                async with db.transaction(write=True) as tx:
                    await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.copied_input.source_session_id','other') "
                                     "WHERE session_id=? AND seq=0", (sid,))
                for context_id in ("carrier", "different"):
                    async with db.transaction(write=True) as tx:
                        await tx.execute("UPDATE messages SET tool_input=json_set(tool_input,'$.request_context.request_id',?) "
                                         "WHERE session_id=? AND seq=0", (context_id, sid))
                    conflict = await get_handoff_draft(manager, sid, user_id=session.user_id, request_id="confirmed", attempt_id=None)
                    assert "Handoff is blocked" in conflict.prompt and "success" not in conflict.prompt
                    for source in (reviewed, member.source, conflict.source):
                        with pytest.raises(ConversationHandoffChanged):
                            await manager.create_session(session.agent_id, "Stale", session.working_dir, backend=backend,
                                                         handoff_source=source)
            async with db.transaction(write=True) as tx:
                await tx.execute("DELETE FROM messages WHERE session_id=? AND seq=0", (sid,))
            standalone = await get_handoff_draft(manager, sid, user_id=session.user_id, request_id="confirmed", attempt_id=None)
            assert "Goal of confirmed" in standalone.prompt and "success" in standalone.prompt
    for paged in (False, True):
        if paged:
            async with db.transaction(write=True) as tx:
                await tx.execute_many(
                    "INSERT INTO messages(session_id,seq,role,type,content) VALUES (?,?,'system','text','\"padding\"')",
                    [(session.id, seq) for seq in range(4, 68)],
                )
        for request in ("confirmed", "unknown"):
            selected = await get_handoff_draft(manager, session.id, user_id=session.user_id, request_id=request, attempt_id=None)
            assert selected.source.request_id == request and f"Goal of {request}" in selected.prompt
            progress = selected.prompt.split("## Verified progress")[1].split("## Recorded file")[0]
            if request == "confirmed":
                assert selected.source.attempt_id == "attempt"
                assert "Carrier request `carrier`" in progress and "success" in progress
                assert f"/api/sessions/{session.id}/messages/3" in progress
                assert "does not prove" in progress
                repeated = await get_handoff_draft(manager, session.id, user_id=session.user_id,
                                                   request_id=request, attempt_id="attempt")
                assert repeated == selected
            else:
                assert "success" not in progress and "no verified terminal" in progress


async def test_handoff_does_not_require_a_terminal_body_to_identify_an_attempt(native_runtime):
    manager, db, session, *_ = native_runtime
    await db.admit_client_submission(session.id, "old", "digest", "old",
        payload={"content": "Legacy goal", "attachment_ids": []}, receipt={"accepted": True})
    await db.claim_client_submission(session.id, "old", owner="old", generation="test")
    await db.append_message(session_id=session.id, seq=0, role="user", type="text", content="Legacy goal",
                            tool_input={"request_context": {"request_id": "old", "source": "human"}})
    await db.record_terminal(session_id=session.id, request_id="old", seq=1, role="system", type="result",
                             content={"kind": "outcome", "request_id": "old", "status": "success"}, created_at="time")
    for context in (None, {"request_id": "old", "attempt_id": None}, {"request_id": "old", "attempt_id": "saved"}):
        attempt = context and context["attempt_id"]
        if context:
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE messages SET content=content||?,tool_input=? WHERE session_id=? AND seq=1",
                                 (" " * (17000 if attempt else 0), json.dumps({"attempt_context": context}), session.id))
        draft = await get_handoff_draft(manager, session.id, user_id=session.user_id, request_id="old", attempt_id=None)
        assert draft.source.attempt_id == attempt
        assert "Legacy goal" in draft.prompt and ("terminal omitted" in draft.prompt) == bool(attempt)
        await manager.create_session(session.agent_id, "Target", session.working_dir, backend="codex", handoff_source=draft.source)


async def test_unresolved_attempts_are_limited_after_matching_outcomes(acp_installation):
    boot, db, work, agent = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent)
        endpoint = f"/api/sessions/{sid}/handoff-draft"
        async with db.transaction(write=True) as tx:
            await tx.execute_many(
                "INSERT INTO client_submissions(session_id,client_id,payload_sha256,request_id,delivery_state) "
                "VALUES (?,?,'',?,?)",
                [(sid, str(i), f"old-{i}", "none" if i == 16 else "unknown") for i in range(17)],
            )
        latest = (await _turn(address, sid, "latest", "Finished", match_request=True))[-1]
        prompt = (await client.get(endpoint)).json()["prompt"]
        assert "Saved outcome" in prompt
        unresolved = prompt.split("## Unknown inputs and unresolved effects")[1]
        assert latest["request_id"] not in unresolved
        assert unresolved.count("Request `old-") == 16
        assert "Request `old-16`: unknown, no delivery record" in unresolved
        assert "Request `old-1`: unknown, delivery unknown" in unresolved
        assert "Additional unresolved inputs omitted after 16" in unresolved
        async with db.transaction(write=True) as tx:
            await tx.execute("DELETE FROM client_submissions WHERE session_id=? AND client_id<>'latest'", (sid,))
            await tx.execute(
                "UPDATE client_submissions SET native_inputs=json_insert(native_inputs,'$[#]',"
                "json_set(json_extract(native_inputs,'$[0]'),'$.attempt_id','another-attempt')) WHERE session_id=?", (sid,),
            )
        retry = (await client.get(endpoint)).json()
        assert retry["source"]["attempt_id"] == "another-attempt"
        assert "Saved outcome" not in retry["prompt"]
        assert "attempt `another-attempt`: done, delivery confirmed, outcome unverified" in retry["prompt"]
        assert "Additional unresolved inputs" not in retry["prompt"]
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE messages SET tool_input=json_set(tool_input,'$.attempt_context.request_id','other') "
                "WHERE session_id=? AND terminal_request_id=?", (sid, latest["request_id"]),
            )
        # Independent native input evidence still proves the original attempt,
        # even though the terminal cannot prove an outcome.
        independent = (await client.get(endpoint, params={key: latest[key] for key in ("request_id", "attempt_id")})).json()
        assert "Finished" in independent["prompt"] and "Saved outcome" not in independent["prompt"]
        await _conversation(client, work, agent, handoff_source=independent["source"])


async def test_draft_keeps_the_earlier_effect_gap_after_a_new_success(acp_installation):
    boot, db, work, agent = acp_installation
    async with boot() as (client, address):
        original = await _conversation(client, work, agent)
        blocking = (await _turn(address, original, "older", "fixture answer max_turn_requests", match_request=True))[-1]
        async with db.transaction(write=True) as tx:
            await tx.execute(
                "UPDATE messages SET tool_input=json_set(tool_input,'$.acp_resume_exit.effects_settled',json('false')) "
                "WHERE session_id=? AND terminal_request_id=?", (original, blocking["request_id"]),
            )
        later = (await _turn(address, original, "later", "New successful turn", match_request=True))[-1]
        assert later["content"]["status"] == "success"
        async with db.transaction(write=True) as tx:
            await tx.execute_many(
                "INSERT INTO messages(session_id,seq,role,type,content) VALUES (?,?,'system','text','\"padding\"')",
                [(original, seq) for seq in range(100, 164)],
            )
        endpoint = f"/api/sessions/{original}/handoff-draft"
        latest = (await client.get(endpoint)).json()
        assert latest["source"]["request_id"] == later["request_id"]
        response = await client.get(endpoint, params={"request_id": blocking["request_id"], "attempt_id": blocking["attempt_id"]})
        assert response.status_code == 200, response.text
        selected = response.json()
        assert selected["source"]["request_id"] == blocking["request_id"]
        assert selected["source"]["attempt_id"] == blocking["attempt_id"]
        for draft in (latest, selected):
            effects = draft["prompt"].split("## Unknown inputs and unresolved effects", 1)[1]
            assert f"Request `{blocking['request_id']}`, attempt `{blocking['attempt_id']}`" in effects
            assert "unresolved tool or child effects" in effects
            assert f"/api/sessions/{original}/messages/" in effects
        target = await _conversation(client, work, agent, handoff_source=selected["source"])
        assert (await client.get(f"/api/sessions/{target}?view=browser")).json()["handoff_source"] == selected["source"]
        params = {key: blocking[key] for key in ("request_id", "attempt_id")}
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET content=content||? WHERE session_id=? AND terminal_request_id=?",
                             (" " * 17000, original, blocking["request_id"]))
        for selection in ({}, params):
            oversized = (await client.get(endpoint, params=selection)).json()["prompt"]
            assert f"Request `{blocking['request_id']}`: terminal omitted" in oversized
            assert "external effects could not be verified" in oversized
            assert "0 oversized or unreadable" not in oversized
        async with db.transaction(write=True) as tx:
            await tx.execute("DELETE FROM messages WHERE session_id=? AND terminal_request_id=?",
                             (original, blocking["request_id"]))
        missing = (await client.get(endpoint, params=params)).json()["prompt"]
        # A bounded read can omit the later request's terminal independently.
        request = f"Request `{blocking['request_id']}`"
        assert f"{request}: terminal omitted" not in missing
        assert any(request in line and "outcome unverified" in line for line in missing.splitlines())


@pytest.mark.parametrize("source_starts_first", [True, False])
async def test_source_attempt_without_body_blocks_first_handoff_frame(acp_installation, monkeypatch, source_starts_first):
    boot, _, work, agent = acp_installation
    prepared, release_source = asyncio.Event(), asyncio.Event()
    async with boot() as (client, address), connect(address) as socket:
        original = await _conversation(client, work, agent)
        await _turn(address, original, "original", "Original work")
        draft = (await client.get(f"/api/sessions/{original}/handoff-draft")).json()
        target = await _conversation(client, work, agent, handoff_source=draft["source"])
        prepare = OwnerRuntime._prepare_input

        async def hold_source(owner, configured, request, execution):
            if configured.id == original:
                prepared.set()
                await release_source.wait()
            return await prepare(owner, configured, request, execution)

        monkeypatch.setattr(OwnerRuntime, "_prepare_input", hold_source)
        if not source_starts_first:
            (work / "hold-new-session").touch()
        edited = "Edited draft. Keep this text."
        try:
            if source_starts_first:
                await _send(socket, original, "new-source", "Source has no body yet")
                await asyncio.wait_for(prepared.wait(), 5)
            await socket.send(json.dumps({
                "type": "send_message", "session_id": target, "client_request_id": "first-handoff",
                "content": edited, "expected_backend": BACKEND, "handoff_source": draft["source"],
            }))
            receipt = (await _events(socket, lambda event: event.get("client_request_id") == "first-handoff"))[-1]
            if source_starts_first:
                assert receipt["accepted"] is False and receipt["code"] == "handoff_source_changed"
                empty = await client.get(f"/api/sessions/{target}/submissions/first-handoff")
                assert empty.status_code == 404
            else:
                assert receipt["accepted"], receipt
                async with asyncio.timeout(5):
                    while not any(frame.get("waiting_for_new_session") for frame in _wire(work)):
                        await asyncio.sleep(0.01)
                await _send(socket, original, "new-source", "Source has no body yet")
                await asyncio.wait_for(prepared.wait(), 5)
                detail = (await client.get(f"/api/sessions/{original}?view=browser")).json()
                assert [row["content"] for row in detail["messages"] if row["role"] == "user"] == ["Original work"]
                (work / "release-new-session").touch()
                terminal = (await _events(socket, lambda event: event.get("request_id") == receipt["request_id"]
                                          and event["type"] == "result" and event.get("terminal")))[-1]
                assert terminal["tool_input"]["rejected_input"]["client_request_id"] == "first-handoff"
                saved = (await client.get(f"/api/sessions/{target}/submissions/first-handoff")).json()
                assert saved["execution"]["state"] == "withdrawn"
                assert saved["execution"]["reason_code"] == "handoff_source_changed"
                assert saved["execution"]["recoverable_input"]
                assert saved["input"]["content"] == edited
                after = (await client.get(f"/api/sessions/{target}?view=browser")).json()
                assert after["handoff_source"] == draft["source"]
                assert after["fork_prefilled_prompt"] is None
            assert not any(frame.get("prompt") == edited for frame in _wire(work))
        finally:
            (work / "release-new-session").touch()
            release_source.set()
        await _events(socket, lambda event: event.get("session_id") == original
                      and event["type"] == "result" and event.get("terminal"))
        renewed = (await client.get(f"/api/sessions/{original}/handoff-draft")).json()["source"]
        assert renewed["revision"] != draft["source"]["revision"]
        if source_starts_first:
            original_receipt = (await client.post(f"/api/sessions/{target}/submissions", json={
                "client_request_id": "first-handoff", "content": edited, "expected_backend": BACKEND,
                "handoff_source": draft["source"],
            })).json()
            assert not original_receipt["accepted"] and original_receipt["code"] == "handoff_source_changed"
        retry = {
            "client_request_id": "reviewed-handoff", "content": edited, "expected_backend": BACKEND,
            "handoff_source": renewed,
        }
        if not source_starts_first:
            retry["recovery_of_client_id"] = "first-handoff"
        next_input = (await client.post(f"/api/sessions/{target}/submissions", json=retry)).json()
        assert next_input["accepted"], next_input
        await _events(socket, lambda event: event.get("request_id") == next_input["request_id"]
                      and event["type"] == "result" and event.get("terminal"))
        assert [frame["prompt"] for frame in _wire(work) if frame.get("prompt") == edited] == [edited]


async def test_same_opening_id_remains_idempotent_after_a_lookup_missed_admission(acp_installation):
    boot, _, work, agent = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        source = await _conversation(client, work, agent)
        await _turn(address, source, "origin", "Original goal")
        draft = (await client.get(f"/api/sessions/{source}/handoff-draft")).json()
        target = await _conversation(client, work, agent, handoff_source=draft["source"])
        submit = f"/api/sessions/{target}/submissions"
        original = {"client_request_id": "opening", "content": "Edited opening", "expected_backend": BACKEND,
                    "handoff_source": draft["source"]}
        assert (await client.get(submit + "/opening")).status_code == 404
        await socket.send(json.dumps({"type": "send_message", "session_id": target, **original}))
        first = (await _events(socket, lambda event: event.get("client_request_id") == "opening"))[-1]
        assert first["accepted"], first
        same = (await client.post(submit, json=original)).json()
        assert same["accepted"] and same["request_id"] == first["request_id"]
        await _events(socket, lambda event: event.get("request_id") == first["request_id"]
                      and event["type"] == "result" and event.get("terminal"))
        again = (await client.post(submit, json=original)).json()
        assert again["request_id"] == first["request_id"]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Original goal", "Edited opening"]


async def test_close_requires_a_valid_binding_or_the_targets_confirmed_human_opening(acp_installation):
    boot, db, work, agent = acp_installation
    async with boot() as (client, address):
        target = await _conversation(client, work, agent)
        await _turn(address, target, "ordinary", "No handoff")
        unused = f"/api/sessions/{target}/submission"
        query = {"client_id": "unused/close-handoff"}
        for source in ({"session_id": "origin", "revision": "invalid"}, {"session_id": target, "revision": "a" * 64}):
            async with db.transaction(write=True) as tx:
                await tx.execute("UPDATE sessions SET fork_metadata=? WHERE id=?",
                                 (json.dumps({"handoff_source": source}), target))
            assert (await client.post(unused + "/close-handoff", params=query)).status_code == 404
        # An input can be present without proving a consumed binding.
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE sessions SET fork_metadata=NULL WHERE id=?", (target,))
        for origin, delivery in ((target, "confirmed"), ("origin", "unknown")):
            async with db.transaction(write=True) as tx:
                await tx.execute(
                    "UPDATE client_submissions SET delivery_state=?,payload=json_set(payload,'$.handoff_source',json(?)) "
                    "WHERE session_id=? AND client_id='ordinary'",
                    (delivery, json.dumps({"session_id": origin, "revision": "a" * 64}), target),
                )
            assert (await client.post(unused + "/close-handoff", params=query)).status_code == 404
            assert (await client.get(unused, params=query)).status_code == 404


@pytest.mark.parametrize("close_first", [False, True])
async def test_opening_and_close_compete_for_one_receipt(acp_installation, monkeypatch, close_first):
    boot, db, work, agent = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        source = await _conversation(client, work, agent)
        draft = (await client.get(f"/api/sessions/{source}/handoff-draft")).json()
        target = await _conversation(client, work, agent, handoff_source=draft["source"])
        submit = f"/api/sessions/{target}/submissions"
        opening = {"client_request_id": "race/中文%2F", "content": "Only once", "expected_backend": BACKEND,
                   "handoff_source": draft["source"]}
        # Pause one contender immediately before its write transaction.
        entered, release = asyncio.Event(), asyncio.Event()
        method = "admit_client_submission" if close_first else "close_handoff_admission"
        write = getattr(db, method)

        async def paused(*args, **kwargs):
            entered.set()
            await release.wait()
            return await write(*args, **kwargs)

        monkeypatch.setattr(db, method, paused)
        close = f"/api/sessions/{target}/submission/close-handoff?client_id=race%2F中文%252F"
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            late = tasks.create_task(client.post(submit, json=opening) if close_first else client.post(close))
            await entered.wait()
            first = await (client.post(close) if close_first else client.post(submit, json=opening))
            release.set()
        status = (await client.get(f"/api/sessions/{target}/submission", params={"client_id": "race/中文%2F"})).json()
        for result in (first.json(), late.result().json(), status):
            assert result["client_request_id"] == opening["client_request_id"]
            assert result["request_id"] == status["request_id"] and result["accepted"] is not close_first
        if close_first:
            assert status["code"] == "handoff_admission_closed" and not status.get("input")
            assert status["execution"]["delivery_state"] == "none"
        else:
            await _events(socket, lambda event: event.get("request_id") == status["request_id"]
                          and event["type"] == "result" and event.get("terminal"))
        assert sum(frame.get("prompt") == "Only once" for frame in _wire(work)) == int(not close_first)


@pytest.mark.parametrize("accepted_before_close", [False, True])
async def test_close_opening_resolves_the_original_id_across_archive(acp_installation, accepted_before_close):
    boot, db, work, agent = acp_installation
    _, foreign_token = await create_account(db, username="foreign-handoff", extra_roots=[work])
    async with boot() as (client, address), connect(address) as socket:
        source = await _conversation(client, work, agent)
        await _turn(address, source, "origin", "Original goal")
        draft = (await client.get(f"/api/sessions/{source}/handoff-draft")).json()
        target = await _conversation(client, work, agent, handoff_source=draft["source"])
        path = f"/api/sessions/{target}"
        submit = path + "/submissions"
        original = {"client_request_id": "opening", "content": "My edited opening", "expected_backend": BACKEND,
                    "handoff_source": draft["source"]}
        assert (await client.get(submit + "/opening")).status_code == 404
        if accepted_before_close:
            admitted = (await client.post(submit, json=original)).json()
            assert admitted["accepted"], admitted
            await _events(socket, lambda event: event.get("request_id") == admitted["request_id"]
                          and event["type"] == "result" and event.get("terminal"))
        assert (await client.post(path + "/archive?replace=false")).status_code == 204
        if accepted_before_close:
            await socket.send(json.dumps({"type": "send_message", "session_id": target, **original}))
            denied = (await _events(socket, lambda event: event.get("client_request_id") == "opening"))[-1]
            assert not denied["accepted"] and denied["message"] == "Session not found"
        foreign = await client.post(submit + "/opening/close-handoff", headers={"Authorization": f"Bearer {foreign_token}"})
        assert foreign.status_code == 404
        ordinary = await client.post(f"/api/sessions/{source}/submissions/absent/close-handoff")
        assert ordinary.status_code == 404
        resolved = await client.post(submit + "/opening/close-handoff")
        assert resolved.status_code == 200, resolved.text
        receipt = resolved.json()
        assert receipt["client_request_id"] == "opening"
        assert receipt["accepted"] == accepted_before_close
        if accepted_before_close:
            assert receipt["request_id"] == admitted["request_id"]
            assert receipt["execution"]["delivery_state"] == "confirmed"
        else:
            assert receipt["code"] == "handoff_admission_closed"
            assert receipt["execution"]["delivery_state"] == "none" and not receipt["execution"]["recoverable_input"]
            assert not receipt.get("input")
        assert (await client.post(submit + "/opening/close-handoff")).json() == receipt

        prior = (await client.get(path + "/restoration")).json()
        restored = await client.post(path + "/unarchive", json={"operation_id": "restore",
            "service_generation": prior["service_generation"]})
        assert restored.status_code == 200 and restored.json()["state"] == "finished", restored.text
        await socket.send(json.dumps({"type": "send_message", "session_id": target, **original}))
        duplicate = (await _events(socket, lambda event: event.get("client_request_id") == "opening"))[-1]
        assert duplicate["request_id"] == receipt["request_id"] and duplicate["accepted"] == accepted_before_close
        if not accepted_before_close:
            assert not any(frame.get("prompt") == original["content"] for frame in _wire(work))
            reviewed = (await client.post(submit, json={**original, "client_request_id": "after-review"})).json()
            assert reviewed["accepted"] and reviewed["request_id"] != receipt["request_id"]
            await _events(socket, lambda event: event.get("request_id") == reviewed["request_id"]
                          and event["type"] == "result" and event.get("terminal"))
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Original goal", original["content"]]


async def test_closed_opening_leaves_its_empty_conversation_eligible_for_an_engine_switch(acp_installation):
    boot, db, work, agent = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        source = await _conversation(client, work, agent)
        await _turn(address, source, "origin", "Original goal")
        draft = (await client.get(f"/api/sessions/{source}/handoff-draft")).json()
        target = await _conversation(client, work, agent, handoff_source=draft["source"])
        path = f"/api/sessions/{target}"
        closed = await client.post(path + "/submissions/opening/close-handoff")
        assert closed.status_code == 200 and closed.json()["code"] == "handoff_admission_closed", closed.text

        live = (await client.get(path)).json()
        assert not live["messages"] and not live["has_inputs"]
        listing = (await client.get("/api/sessions")).json()
        assert not next(row for row in listing if row["id"] == target)["has_inputs"]
        assert (await client.post(path + "/archive?replace=false")).status_code == 204
        archived = (await client.get(path)).json()
        assert not archived["messages"] and not archived["has_inputs"]
        listing = (await client.get("/api/sessions?include_archived=true")).json()
        assert not next(row for row in listing if row["id"] == target)["has_inputs"]

        lookup = (await client.get(path + "/restoration")).json()
        restored = await client.post(path + "/unarchive", json={"operation_id": "restore-for-engine-switch",
            "service_generation": lookup["service_generation"]})
        assert restored.status_code == 200 and restored.json()["state"] == "finished", restored.text
        current = (await client.get(path)).json()
        changed = await client.patch(path, json={"expected_backend": BACKEND,
            "expected_configuration_version": current["configuration_version"], "backend": "codex",
            "model": None, "reasoning_effort": None, "service_tier": None, "credential_id": None})
        assert changed.status_code == 200 and changed.json()["backend"] == "codex", changed.text
        assert not changed.json()["has_inputs"] and changed.json()["handoff_source"] == draft["source"]
        await socket.send(json.dumps({"type": "send_message", "session_id": target, "client_request_id": "opening",
            "content": "Never admitted", "expected_backend": BACKEND, "handoff_source": draft["source"]}))
        late = (await _events(socket, lambda event: event.get("client_request_id") == "opening"))[-1]
        assert not late["accepted"] and late["request_id"] == closed.json()["request_id"]
        assert not await db.load_messages(target)
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Original goal"]


@pytest.mark.parametrize("managed_restart", [False, True])
@pytest.mark.parametrize("original_unknown", [False, True])
async def test_cold_handoff_needs_its_own_writer_proof(acp_installation, managed_restart, original_unknown):
    boot, db, work, agent = acp_installation
    async with boot() as (client, address):
        original = await _conversation(client, work, agent)
        prompt = "fixture executor RPC error" if original_unknown else "fixture answer max_turn_requests"
        terminal = (await _turn(address, original, "source", prompt))[-1]
        request = terminal["request_id"]
    async with db.transaction(write=True) as tx:
        await tx.execute(
            "UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit') "
            "WHERE session_id=? AND terminal_request_id=?", (original, request),
        )
        await tx.execute(
            "UPDATE client_submissions SET process_group=NULL WHERE session_id=? AND request_id=?", (original, request),
        )

    async with boot(previous_writers_retired=managed_restart) as (client, address), connect(address) as socket:
        old = (await client.get(f"/api/sessions/{original}/submissions/source")).json()
        assert old["execution"]["delivery_state"] == ("unknown" if original_unknown else "confirmed")
        assert old["execution"]["state"] == ("unknown" if original_unknown else "done")
        draft = (await client.get(f"/api/sessions/{original}/handoff-draft")).json()
        target = await _conversation(client, work, agent, handoff_source=draft["source"])
        edited = "Continue from reviewed facts"
        payload = {"client_request_id": "opening", "content": edited, "expected_backend": BACKEND,
                   "handoff_source": draft["source"]}
        submit = f"/api/sessions/{target}/submissions"
        response = await client.post(submit, json=payload)
        assert response.status_code == 200, response.text
        receipt = response.json()
        if managed_restart:
            assert receipt["accepted"], receipt
            assert receipt["request_id"] != request
            await _events(socket, lambda event: event.get("request_id") == receipt["request_id"]
                          and event["type"] == "result" and event.get("terminal"))
            assert any(frame.get("prompt") == edited for frame in _wire(work))
            detail = (await client.get(f"/api/sessions/{target}?view=browser")).json()
            assert detail["handoff_source"] is None
            assert detail["fork_prefilled_prompt"] is None
            retry = (await client.post(submit, json=payload)).json()
            assert retry["request_id"] == receipt["request_id"]
            follow_up = (await _turn(address, target, "follow-up", "Next message", match_request=True))[-1]
            assert follow_up["content"]["status"] == "success"
        else:
            assert receipt["accepted"] is False and receipt["code"] == "handoff_writer_unconfirmed"
            assert "isolated directory" in receipt["message"]
            assert "lacks verified retirement" in draft["prompt"]
            assert not any(frame.get("prompt") == edited for frame in _wire(work))
        assert (await client.get(f"/api/sessions/{original}/submissions/source")).json() == old


async def test_live_handoff_keeps_failed_writer_blocked(acp_installation, monkeypatch):
    boot, db, work, agent = acp_installation
    stopped, report_failure, failed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cleanup_error = RuntimeError("Fixture retirement proof failed")
    fatal = []
    original_runs = []
    stop_process = HarnessRun._stop_process
    async with boot() as (client, address), connect(address) as socket:
        original = await _conversation(client, work, agent)

        async def fail_original_retirement(run):
            await stop_process(run)
            if run._config.session_id == original:
                original_runs.append(run)
                stopped.set()
                await report_failure.wait()
                raise cleanup_error

        def observe_fatal(error, *, diagnostic=None):
            fatal.append((error, diagnostic))
            failed.set()

        monkeypatch.setattr(HarnessRun, "_stop_process", fail_original_retirement)
        monkeypatch.setattr(db.health, "fail", observe_fatal)
        await _send(socket, original, "source", "fixture wait for resume assessment stop")
        prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
        await _stop(socket, original, prefix)
        try:
            await asyncio.wait_for(stopped.wait(), 5)
            for failure in [False, True]:
                if failure:
                    report_failure.set()
                    await asyncio.wait_for(failed.wait(), 5)
                draft = (await client.get(f"/api/sessions/{original}/handoff-draft")).json()
                target = await _conversation(client, work, agent, handoff_source=draft["source"])
                receipt = (await client.post(f"/api/sessions/{target}/submissions", json={
                    "client_request_id": "opening", "content": "Do not send until retirement is proven",
                    "expected_backend": BACKEND, "handoff_source": draft["source"],
                })).json()
                assert receipt["accepted"] is False
                assert receipt["code"] == "handoff_writer_unconfirmed"
            assert not any("Do not send" in frame.get("prompt", "") for frame in _wire(work))
            run, = original_runs
            with pytest.raises(RuntimeError) as observed:
                await run.wait_retirement()
            assert observed.value is cleanup_error
            (error, (key, diagnostic)), = fatal
            assert isinstance(error, RuntimeError) and error is not cleanup_error
            assert str(error) == str(cleanup_error)
            assert key == "OCTOPUS_AGY_ATTEMPT"
            detail = json.loads(diagnostic)
            assert detail["session_id"] == original and detail["resource_state"] == "failed"
        finally:
            report_failure.set()


@pytest.mark.parametrize("delivery_confirmed", [True, False])
async def test_cold_opening_uses_its_own_delivery_evidence_without_a_terminal(acp_installation, delivery_confirmed):
    boot, db, work, agent = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        original = await _conversation(client, work, agent)
        await _turn(address, original, "source", "Original")
        draft = (await client.get(f"/api/sessions/{original}/handoff-draft")).json()
        target = await _conversation(client, work, agent, handoff_source=draft["source"])
        opening = (await client.post(f"/api/sessions/{target}/submissions", json={
            "client_request_id": "opening", "content": "Original opening", "expected_backend": BACKEND,
            "handoff_source": draft["source"],
        })).json()
        assert opening["accepted"], opening
        await _events(socket, lambda event: event.get("request_id") == opening["request_id"]
                      and event["type"] == "result" and event.get("terminal"))

    # Keep the real native acknowledgment in the positive case. The product
    # terminal and consumption of the composer binding did not commit.
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE sessions SET fork_metadata=? WHERE id=?",
                         (json.dumps({"handoff_source": draft["source"], "acp_history_unverified": ["retained"]}), target))
        await tx.execute("DELETE FROM messages WHERE session_id=? AND terminal_request_id=?", (target, opening["request_id"]))
        if delivery_confirmed:
            await tx.execute("UPDATE client_submissions SET execution_state='running' WHERE session_id=?", (target,))
        else:
            await tx.execute(
                "UPDATE client_submissions SET execution_state='running',delivery_state='unknown',"
                "native_inputs=json_set(json_remove(native_inputs,'$[0].acceptance_source','$[0].stop_reason'),"
                "'$[0].state','unknown') WHERE session_id=?", (target,),
            )

    async with boot(previous_writers_retired=True) as (client, address):
        detail = (await client.get(f"/api/sessions/{target}?view=browser")).json()
        receipt = (await client.get(f"/api/sessions/{target}/submissions/opening")).json()
        assert detail["acp_history_unverified"] == ["retained"]
        assert receipt["execution"]["delivery_state"] == ("confirmed" if delivery_confirmed else "unknown")
        assert not receipt.get("outcome")
        if delivery_confirmed:
            assert detail["handoff_source"] is None
            # A second tab lost its POST before admission. The first tab has
            # already consumed the binding, even without a business outcome.
            unused = f"/api/sessions/{target}/submission"
            query = {"client_id": "other-tab/recovery"}
            assert (await client.get(unused, params=query)).status_code == 404
            closed = await client.post(unused + "/close-handoff", params=query)
            assert closed.status_code == 200, closed.text
            refusal = closed.json()
            assert not refusal["accepted"] and refusal["code"] == "handoff_admission_closed"
            assert refusal["execution"]["state"] == "withdrawn" and not refusal.get("input")
            assert (await client.get(unused, params=query)).json() == refusal
            assert (await _turn(address, target, "ordinary", "Continue without a second opening", match_request=True))[-1]["terminal"]
            draft = (await client.get(f"/api/sessions/{target}/handoff-draft")).json()
            assert "Continue without a second opening" in draft["prompt"]
            unresolved = draft["prompt"].split("## Unknown inputs and unresolved effects")[1]
            assert f"Request `{opening['request_id']}`" in unresolved
            assert "delivery confirmed, outcome unverified" in unresolved
            assert draft["source"]["request_id"] not in unresolved
            assert sum(frame.get("prompt") == "Original opening" for frame in _wire(work)) == 1
        else:
            assert detail["handoff_source"] == draft["source"]
            response = (await client.post(f"/api/sessions/{target}/submissions", json={
                "client_request_id": "would-open-twice", "content": "Do not open twice", "expected_backend": BACKEND,
                "handoff_source": draft["source"],
            })).json()
            assert response["accepted"] is False and response["code"] == "handoff_opening_pending"
            assert not any(frame.get("prompt") == "Do not open twice" for frame in _wire(work))


async def test_unknown_live_opening_keeps_the_binding_through_restart(acp_installation):
    boot, _, work, agent = acp_installation
    async with boot() as (client, address), connect(address) as socket:
        original = await _conversation(client, work, agent)
        await _turn(address, original, "origin", "Original")
        source = (await client.get(f"/api/sessions/{original}/handoff-draft")).json()["source"]
        target = await _conversation(client, work, agent, handoff_source=source)
        endpoint = f"/api/sessions/{target}/submissions"
        common = {"expected_backend": BACKEND, "handoff_source": source}
        opening = (await client.post(endpoint, json={**common, "client_request_id": "opening",
                                                     "content": "fixture partial terminal"})).json()
        assert opening["accepted"], opening
        await _events(socket, lambda event: event.get("request_id") == opening["request_id"]
                      and event["type"] == "result" and event.get("terminal"))
        status = (await client.get(endpoint + "/opening")).json()
        assert status["execution"]["delivery_state"] == "unknown"
        live = (await client.get(f"/api/sessions/{target}?view=browser")).json()
        assert live["handoff_source"] == source
        blocked = (await client.post(endpoint, json={**common, "client_request_id": "later-live",
                                                     "content": "Do not send before review"})).json()
        assert not blocked["accepted"] and blocked["code"] == "handoff_opening_pending"

    async with boot(previous_writers_retired=True) as (client, _):
        cold = (await client.get(f"/api/sessions/{target}?view=browser")).json()
        assert cold["handoff_source"] == source
        blocked = (await client.post(endpoint, json={**common, "client_request_id": "later-cold",
                                                     "content": "Do not send after restart"})).json()
        assert not blocked["accepted"] and blocked["code"] == "handoff_opening_pending"
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Original", "fixture partial terminal"]


@pytest.mark.parametrize("lost", ["directory", "retirement"])
async def test_lost_authority_between_preflight_and_first_write_keeps_edits(acp_installation, monkeypatch, lost):
    boot, db, work, agent = acp_installation
    reached_write, revoked = asyncio.Event(), asyncio.Event()
    edited = "Keep my edited handoff"
    async with boot() as (client, address), connect(address) as socket:
        original = await _conversation(client, work, agent)
        await _turn(address, original, "origin", "Original")
        source = (await client.get(f"/api/sessions/{original}/handoff-draft")).json()["source"]
        target = await _conversation(client, work, agent, handoff_source=source)
        bind = HarnessRun.bind_business_write

        def pause_at_first_write(run, guard):
            async def wait_for_revocation(write):
                reached_write.set()
                await revoked.wait()
                await guard(write)

            return bind(run, wait_for_revocation if guard is not None else None)

        monkeypatch.setattr(HarnessRun, "bind_business_write", pause_at_first_write)
        endpoint = f"/api/sessions/{target}/submissions"
        try:
            opening = (await client.post(endpoint, json={"expected_backend": BACKEND, "handoff_source": source,
                                                         "client_request_id": "opening", "content": edited})).json()
            assert opening["accepted"], opening
            await asyncio.wait_for(reached_write.wait(), 5)
            async with db.transaction(write=True) as tx:
                if lost == "directory":
                    await tx.execute("UPDATE users SET extra_roots='[]' WHERE id=(SELECT user_id FROM sessions WHERE id=?)", (target,))
                else:
                    await tx.execute("UPDATE client_submissions SET process_group=NULL WHERE session_id=?", (original,))
        finally:
            revoked.set()
        await _events(socket, lambda event: event.get("request_id") == opening["request_id"]
                      and event["type"] == "result" and event.get("terminal"))
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Original"]
        status = (await client.get(endpoint + "/opening")).json()
        assert status["execution"]["state"] == "withdrawn"
        assert status["execution"]["reason_code"] == (
            "handoff_authority_changed" if lost == "directory" else "handoff_writer_unconfirmed"
        )
        assert status["execution"]["recoverable_input"]
        assert status["input"]["content"] == edited
