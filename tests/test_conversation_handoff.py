"""Evidence-backed conversation handoff through the public product paths."""

import asyncio
import json

import pytest
from websockets.asyncio.client import connect

from server.db.transaction import OptionalReadBudgetExceeded, Transaction
from server.harness.run import HarnessRun
from server.sessions.owner_runtime import OwnerRuntime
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


async def test_draft_links_paired_file_evidence_and_does_not_repeat_the_current_file(acp_installation):
    boot, _, work, agent = acp_installation
    async with boot() as (client, address):
        original = await _conversation(client, work, agent)
        await _turn(address, original, "source", "fixture rewind files")
        response = await client.get(f"/api/sessions/{original}/handoff-draft")
        assert response.status_code == 200, response.text
        verified = response.json()["prompt"].split("## Recorded file evidence", 1)[1].split("## Unknown inputs", 1)[0]
        assert str(work / "strong.txt") in verified
        assert f"/api/sessions/{original}/messages/" in verified
        for unproved in ["failed.txt", "cancelled.txt", "pending.txt", "conflict.txt", "reused.txt", "traversal.txt", "relative.txt"]:
            assert unproved not in verified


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
    stop_process = HarnessRun._stop_process
    async with boot() as (client, address), connect(address) as socket:
        original = await _conversation(client, work, agent)

        async def fail_original_retirement(run):
            await stop_process(run)
            if run._config.session_id == original:
                stopped.set()
                await report_failure.wait()
                raise cleanup_error

        def observe_fatal(error, *, diagnostic=None):
            assert error is cleanup_error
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
                         (json.dumps({"handoff_source": draft["source"]}), target))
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
        assert receipt["execution"]["delivery_state"] == ("confirmed" if delivery_confirmed else "unknown")
        assert not receipt.get("outcome")
        if delivery_confirmed:
            assert detail["handoff_source"] is None
            assert (await _turn(address, target, "ordinary", "Continue without a second opening", match_request=True))[-1]["terminal"]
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


async def test_revoked_directory_between_preflight_and_first_write_keeps_edits(acp_installation, monkeypatch):
    boot, db, work, agent = acp_installation
    reached_write, directory_revoked = asyncio.Event(), asyncio.Event()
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
                await directory_revoked.wait()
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
                await tx.execute("UPDATE users SET extra_roots='[]' WHERE id=(SELECT user_id FROM sessions WHERE id=?)", (target,))
        finally:
            directory_revoked.set()
        await _events(socket, lambda event: event.get("request_id") == opening["request_id"]
                      and event["type"] == "result" and event.get("terminal"))
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Original"]
        status = (await client.get(endpoint + "/opening")).json()
        assert status["execution"]["state"] == "withdrawn"
        assert status["execution"]["recoverable_input"]
        assert status["input"]["content"] == edited
