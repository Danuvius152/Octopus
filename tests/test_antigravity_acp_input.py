"""ACP turn and steer admission, dispatch, stop, and attempt deadlines."""

import asyncio
import json
import logging
import sqlite3
import time
from contextlib import asynccontextmanager, closing
from dataclasses import replace

import httpx
import pytest
from websockets.asyncio.client import connect

from server import fork_helpers, mcp_http
from server.config import settings
from server.database import Database
from server.db.base import DatabaseBusy
from server.db.schema import CURRENT_VERSION
from server.db.transaction import Transaction
from server.deps import get_session_manager
from server.harness import (
    antigravity_acp,
    get_harness,
)
from server.harness.antigravity_acp import AntigravityDriver
from server.harness.antigravity_resume import AcpResumeInputProof
from server.harness.driver import SteerNotAccepted
from server.harness.run import HarnessRun
from server.mcp_identity import (
    McpInputGate,
    current_scope,
    mcp_input_gate,
    mint,
    scope_is_live,
    verify,
)
from server.process_groups import group_exists
from server.session_results import LiveReply
from server.sessions.runtime_types import SessionOwnerUnavailable
from server.storage_verification import verify_main
from tests.accounts import create_account
from tests.agy_acp_support import (
    BACKEND,
    NATIVE_SESSION,
    _commit_acp_proof,
    _complete,
    _conversation,
    _events,
    _send,
    _steer,
    _stop,
    _ticket_tools,
    _turn,
    _wire,
)
from tests.agy_acp_support import acp_deadline_clock as acp_deadline_clock
from tests.agy_acp_support import acp_installation as acp_installation
from tests.agy_acp_support import acp_peer as acp_peer
from tests.agy_acp_support import concurrent_acp_profile as concurrent_acp_profile


async def test_acp_resumed_connection_rejects_the_previous_input_target_and_token(acp_installation, concurrent_acp_profile):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        chat = managers[0].get_session(sid)
        release = work / "release-steering"
        await _send(socket, sid, "first", "fixture steering reservation")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        first = chat._run.backend
        target = first.active_input_target
        assert target is not None
        gate = mcp_input_gate(verify(mint(sid, user_id=chat.user_id, run_lease_id=first.run_lease_id)))
        assert gate is not None
        release.touch()
        assert (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1][
            "content"]["status"] == "success"
        release.unlink()

        await _send(socket, sid, "second", "fixture steering reservation")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        second = chat._run.backend
        assert second is not first and second.active_input_target is not None
        try:
            with pytest.raises(SteerNotAccepted, match="original ACP target"):
                await second.steer("Old input must never be written", input_id="stale", target=target)
            async with _ticket_tools(client, chat) as call:
                stale = await call("list", **{gate.binding.field: gate.binding.challenge})
                assert stale.isError and "does not belong to an active permitted input" in str(stale.content)
                assert not (await call("list")).isError
        finally:
            release.touch()
        assert (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1][
            "content"]["status"] == "success"
        openings = [(await db.get_client_submission(sid, key))["native_inputs"][0] for key in ("first", "second")]
        assert {opening["thread_id"] for opening in openings} == {NATIVE_SESSION}
        assert len({opening["connection_generation"] for opening in openings}) == 2
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering reservation"] * 2


@pytest.mark.parametrize(("scenario", "status"), [
    ("", "success"), (" replacement", "success"), (" marked", "success"),
])
async def test_distinct_pending_acp_inputs_keep_output_and_proof_after_main_response(
    acp_installation, concurrent_acp_profile, caplog, scenario, status,
):
    caplog.set_level(logging.DEBUG, logger="server.harness.run")
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering" + scenario)
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            first_receipt = await _steer(managers[0], sid, "steer-1", "same correction")
            first_frames = await _events(socket, lambda event: event["type"] in {"queued", "user_message", "steered"})
            first = first_frames[-1]
            assert (first["type"], first["content"]) == ("user_message", "same correction")
            in_flight = (await db.get_client_submission(sid, "steer-1"))["native_inputs"][0]
            assert in_flight["state"] == "unknown"
            second_receipt = await _steer(managers[0], sid, "steer-2", "same correction")
            rest = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert sum(event["type"] == "user_message" and event.get("content") == "same correction"
                       for event in rest) == 1
            assert "Output after the main RPC" in "".join(
                event["content"] for event in rest if event["type"] == "assistant_delta"
            )
            assert rest[-1]["content"]["status"] == status
            request_id = rest[-1]["request_id"]
            live = LiveReply(request_id, backend=BACKEND)
            for event in [*first_frames, *rest]:
                live.observe(event)
            assert live.missing == "answer_reference_missing"
        for receipt in (first_receipt, second_receipt):
            completion = await _complete(receipt)
            assert completion.state == "unavailable" and completion.outcome is None
        rows = [await db.get_client_submission(sid, key) for key in ("main", "steer-1", "steer-2")]
        proofs = [row["native_inputs"][0] for row in rows]
        assert len({proof["rpc_id"] for proof in proofs}) == 3
        assert [proof["write_order"] for proof in proofs] == [None, 1, 2]
        assert proofs[0]["stop_reason"] == ("cancelled" if scenario == " replacement" else "end_turn")
        assert proofs[1]["response_error_code"] == -32603
        assert proofs[2]["stop_reason"] == "end_turn"
        assert "Ignored an unmatched ACP response" in caplog.text
        marked = scenario == " marked"
        assert [proof["state"] for proof in proofs] == ["accepted" if marked else "unknown", "unknown", "unknown"]
        assert [row["execution_state"] for row in rows] == ["done" if marked else "unknown", "unknown", "unknown"]
        if marked:
            assert any(frame.get("mcp") == "primary marker" and frame["accepted"] for frame in _wire(work))
        messages = await db.load_messages(sid)
        assert [row["content"] for row in messages if row["role"] == "user"] == [
            "fixture steering" + scenario, "same correction", "same correction",
        ]
        assert sum(row["type"] == "result" for row in messages) == 1
        projected = (await client.get(f"/api/sessions/{sid}/submissions/steer-2")).json()
        assert projected["execution"]["state"] == "unknown" and projected.get("outcome") is None
    async with boot():
        restored = await db.read_session_result(sid, request_id)
        assert restored.missing == (live.missing if marked else "input_unconfirmed")
        assert restored.reply_text() == ""


async def test_acp_accepts_later_steer_after_opening_reply_and_uses_write_order(
    acp_installation, concurrent_acp_profile,
):
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering tail-continues")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            await _steer(managers[0], sid, "first", "Same correction")
            frames = await _events(socket, lambda event: (
                event["type"] == "tool_use" and event["tool_use_id"].endswith(":opening-returned")
            ))
            assert not any(frame.get("terminal") for frame in frames)
            await _steer(managers[0], sid, "second", "Same correction")
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering tail-continues", "Same correction", "Same correction",
        ]


@pytest.mark.parametrize("limit", [None, "retention", "pending"], ids=["target-ends", "retention-full", "pending-full"])
async def test_acp_later_steer_stays_unsent_if_its_target_ends_or_retention_is_full(
    acp_installation, concurrent_acp_profile, monkeypatch, limit,
):
    boot, db, work, agent_id = acp_installation
    (work / "hold-tail-response").touch()
    managers = []
    marking, release, responded = asyncio.Event(), asyncio.Event(), asyncio.Event()
    record, receive = db.record_native_input, AntigravityDriver.receive_frame
    tail_rpc = None

    async def hold_later_marker(session_id, request_id, evidence, **kwargs):
        await record(session_id, request_id, evidence, **kwargs)
        if evidence.write_order == 2 and evidence.state == "unknown":
            marking.set()
            await release.wait()

    def observe_tail(driver, io, frame, **kwargs):
        output = receive(driver, io, frame, **kwargs)
        if tail_rpc is not None and frame.get("id") == tail_rpc:
            responded.set()
        return output

    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe_tail)
    monkeypatch.setattr(db, "record_native_input", hold_later_marker)
    if limit == "retention":
        monkeypatch.setattr(antigravity_acp, "MAX_ACP_STEER_WRITE_ORDER", 1)
    elif limit == "pending":
        from server.sessions import owner_runtime
        monkeypatch.setattr(owner_runtime, "_MAX_PENDING_STEERS", 1)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        await _steer(manager, sid, "first", "Written first")
        await _events(socket, lambda event: (
            event["type"] == "tool_use" and event["tool_use_id"].endswith(":opening-returned")
        ))
        tail_rpc = (await db.get_client_submission(sid, "first"))["native_inputs"][0]["rpc_id"]
        later = await manager.start_message(sid, "Later input", client_request_id="later", steerable=True)
        assert later.disposition == ("accepted" if limit == "pending" else "steered")
        try:
            if limit:
                async with asyncio.timeout(5):
                    while ((row := await db.get_client_submission(sid, "later"))["execution_state"] != "pending"
                           or row["receipt"]["disposition"] != "accepted"):
                        await asyncio.sleep(.01)
                assert row["native_inputs"] == []
                reason = f"steer_{limit}_limit"
                projected = (await client.get(f"/api/sessions/{sid}/submissions/later")).json()
                assert (projected["request_id"], projected["disposition"], projected["execution"]["reason_code"]) == (
                    later.request_id, "accepted", reason,
                )
                queued = (await _events(socket, lambda event: event["type"] == "queued"
                                        and event["request_id"] == later.request_id))[-1]
                assert queued["reason_code"] == reason
                item, = queued["dispatch_state"]["items"]
                assert (item["request_id"], item["reason_code"]) == (later.request_id, reason)
            else:
                await asyncio.wait_for(marking.wait(), 5)
            (work / "release-steering").touch()
            await asyncio.wait_for(responded.wait(), 5)
        finally:
            release.set()
            (work / "release-steering").touch()
        assert (await _complete(later)).outcome.status == "success"
        row = await db.get_client_submission(sid, "later")
        assert row["request_id"] == later.request_id and row["reason_code"] is None
        assert [(item["kind"], item["state"]) for item in row["native_inputs"]] == (
            [("start", "accepted")] if limit else [("steer", "rejected"), ("start", "accepted")]
        )
        sent = [frame for frame in _wire(work) if "prompt" in frame]
        assert [frame["prompt"] for frame in sent] == [
            "fixture steering tail-continues", "Written first", "Later input",
        ]
        assert sent[0]["pid"] == sent[1]["pid"] != sent[2]["pid"]


async def test_acp_retention_requeues_all_waiting_steers_with_their_original_reason(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    (work / "hold-tail-response").touch()
    monkeypatch.setattr(antigravity_acp, "MAX_ACP_STEER_WRITE_ORDER", 1)
    entered, release = asyncio.Event(), asyncio.Event()
    steer = AntigravityDriver.steer

    async def hold_first_refusal(driver, io, text, **kwargs):
        if text == "First overflow":
            entered.set()
            await release.wait()
        return await steer(driver, io, text, **kwargs)

    monkeypatch.setattr(AntigravityDriver, "steer", hold_first_refusal)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        await _steer(manager, sid, "written", "Written first")
        await _events(socket, lambda event: (
            event["type"] == "tool_use" and event["tool_use_id"].endswith(":opening-returned")
        ))
        first = await _steer(manager, sid, "overflow-1", "First overflow")
        try:
            await asyncio.wait_for(entered.wait(), 5)
            second = await _steer(manager, sid, "overflow-2", "Second overflow")
            release.set()
            first_notice = (await _events(socket, lambda event: event["type"] == "queued"
                                           and event["request_id"] == first.request_id))[-1]
            reason = "steer_retention_limit"
            for key, receipt in (("overflow-1", first), ("overflow-2", second)):
                row = (await client.get(f"/api/sessions/{sid}/submissions/{key}")).json()
                assert (row["request_id"], row["disposition"], row["execution"]["state"],
                        row["execution"]["reason_code"]) == (receipt.request_id, "accepted", "pending", reason)
                assert (await db.get_client_submission(sid, key))["native_inputs"] == []
            assert [(item["request_id"], item["reason_code"]) for item in first_notice["dispatch_state"]["items"]] == [
                (first.request_id, reason), (second.request_id, reason),
            ]
            second_notice = (await _events(socket, lambda event: event["type"] == "queued"
                                            and event["request_id"] == second.request_id))[-1]
            assert first_notice["reason_code"] == second_notice["reason_code"] == reason
        finally:
            release.set()
            (work / "release-steering").touch()
        for receipt in (first, second):
            completion = await _complete(receipt)
            assert completion.request_id == receipt.request_id and completion.outcome.status == "success"
        sent = [frame for frame in _wire(work) if "prompt" in frame]
        assert [frame["prompt"] for frame in sent] == [
            "fixture steering tail-continues", "Written first", "First overflow", "Second overflow",
        ]
        assert sent[0]["pid"] == sent[1]["pid"] and len({frame["pid"] for frame in sent}) == 3


@pytest.mark.parametrize("cut", ["before-transaction", "during-commit", "commit-busy", "rollback-busy"])
async def test_acp_retention_requeue_takeover_uses_the_committed_submissions(
    acp_installation, concurrent_acp_profile, monkeypatch, cut,
):
    boot, db, work, agent_id = acp_installation
    committed = cut in {"during-commit", "commit-busy"}
    (work / "hold-tail-response").touch()
    monkeypatch.setattr(antigravity_acp, "MAX_ACP_STEER_WRITE_ORDER", 1)
    attempting, release_steer = asyncio.Event(), asyncio.Event()
    cancelling, release_commit = asyncio.Event(), asyncio.Event()
    steer, requeue, commit = AntigravityDriver.steer, db.requeue_unaccepted_input, db.conn.commit
    requeue_owner = None

    async def hold_first_refusal(driver, io, text, **kwargs):
        if text == "First overflow":
            attempting.set()
            await release_steer.wait()
        return await steer(driver, io, text, **kwargs)

    async def hold_requeue(*args, **kwargs):
        nonlocal requeue_owner
        assert kwargs["reason_code"] == "steer_retention_limit"
        requeue_owner = asyncio.current_task()
        if cut == "before-transaction":
            cancelling.set()
            await release_commit.wait()
        return await requeue(*args, **kwargs)

    execute = Transaction.execute

    async def hold_requeue_update(transaction, sql, parameters=()):
        if (asyncio.current_task() is requeue_owner
                and sql.startswith("UPDATE client_submissions SET reason_code=?,receipt=json_set")):
            assert db.conn.in_transaction
            cancelling.set()
            await release_commit.wait()
        return await execute(transaction, sql, parameters)

    async def hold_commit():
        await commit()
        if requeue_owner is not None and db._write_owner is requeue_owner:
            cancelling.set()
            await release_commit.wait()

    monkeypatch.setattr(AntigravityDriver, "steer", hold_first_refusal)
    monkeypatch.setattr(db, "requeue_unaccepted_input", hold_requeue)
    if committed:
        monkeypatch.setattr(db.conn, "commit", hold_commit)
    if cut == "rollback-busy":
        monkeypatch.setattr(Transaction, "execute", hold_requeue_update)
        withdraw_waiting = db.settle_ended_queued_steers
        waiting_busy_once = True

        async def withdraw_after_contention(*args, **kwargs):
            nonlocal waiting_busy_once
            if waiting_busy_once:
                waiting_busy_once = False
                raise DatabaseBusy("First waiting-steer settlement could not acquire the database")
            return await withdraw_waiting(*args, **kwargs)

        monkeypatch.setattr(db, "settle_ended_queued_steers", withdraw_after_contention)
    if cut.endswith("-busy"):
        read_requeued = db.requeued_steer_reasons
        busy_once = True

        async def read_after_contention(*args):
            nonlocal busy_once
            if busy_once:
                busy_once = False
                raise DatabaseBusy("First takeover read could not acquire the database")
            return await read_requeued(*args)

        monkeypatch.setattr(db, "requeued_steer_reasons", read_after_contention)
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        written = await _steer(manager, sid, "written", "Written first")
        await _events(socket, lambda event: (
            event["type"] == "tool_use" and event["tool_use_id"].endswith(":opening-returned")
        ))
        first = await _steer(manager, sid, "overflow-1", "First overflow")
        try:
            await asyncio.wait_for(attempting.wait(), 5)
            second = await _steer(manager, sid, "overflow-2", "Second overflow")
            ordinary = await manager.start_message(sid, "Ordinary queued input", client_request_id="ordinary")
            release_steer.set()
            await asyncio.wait_for(cancelling.wait(), 5)
            owner = manager._session_owners[id(manager.get_session(sid))]
            owner.task.cancel()
            await asyncio.sleep(0)
        finally:
            release_commit.set()
            release_steer.set()
        await asyncio.gather(owner.task, return_exceptions=True)
        async with asyncio.timeout(5):
            while owner.state_cleanup is None:
                await asyncio.sleep(.01)
            await asyncio.shield(owner.state_cleanup)
        reason = "steer_retention_limit"
        rows = [(await client.get(f"/api/sessions/{sid}/submissions/{key}")).json()
                for key in ("overflow-1", "overflow-2", "ordinary")]
        assert [row["request_id"] for row in rows] == [first.request_id, second.request_id, ordinary.request_id]
        overflow_states = ([("accepted", "pending", reason)] * 2 if committed else [
            ("steered", "withdrawn", "session_owner_ended"),
            ("steered", "withdrawn", "session_owner_ended"),
        ])
        assert [(row["disposition"], row["execution"]["state"], row["execution"]["reason_code"]) for row in rows] == [
            *overflow_states, ("accepted", "pending", None),
        ]
        written_row = (await client.get(f"/api/sessions/{sid}/submissions/written")).json()
        assert (written_row["request_id"], written_row["execution"]["state"],
                written_row["execution"]["delivery_state"]) == (written.request_id, "unknown", "unknown")
        snapshot = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["dispatch_state"]
        assert snapshot["paused"]
        assert [(item["request_id"], item.get("reason_code")) for item in snapshot["items"]] == [
            *([(first.request_id, reason), (second.request_id, reason)] if committed else []),
            (ordinary.request_id, None),
        ]
        await _events(socket, lambda event: event.get("dispatch_state") == snapshot)
        if committed:
            for receipt in (first, second):
                completion = await _complete(receipt)
                assert (completion.state, completion.request_id, completion.outcome) == (
                    "unavailable", receipt.request_id, None,
                )
        else:
            for receipt in (first, second):
                completion = await _complete(receipt)
                assert (completion.state, completion.request_id, completion.outcome) == (
                    "withdrawn", receipt.request_id, None,
                )
            assert rows[1]["execution"]["native_inputs"] == []
            assert rows[1]["execution"]["recoverable_input"]
            saved = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
            assert {item["request_id"] for item in saved} == {first.request_id, second.request_id, written.request_id}
        if cut == "rollback-busy":
            user_id = manager.get_session(sid).user_id
            assert (await client.post(f"/api/sessions/{sid}/archive?replace=false")).status_code == 204
            archived = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
            assert any(item["request_id"] == second.request_id and item["execution"]["recoverable_input"] for item in archived)
            await manager.unarchive_session(sid, user_id)
            reopened = (await client.get(f"/api/sessions/{sid}?view=browser")).json()["dispatch_state"]
            assert second.request_id not in {item["request_id"] for item in reopened["items"]}
            recovered = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
            saved_second = next(item for item in recovered if item["request_id"] == second.request_id)
            assert saved_second["preview"] == "Second overflow" and saved_second["execution"]["recoverable_input"]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering tail-continues", "Written first",
        ]


@pytest.mark.parametrize("committed", [True, False])
async def test_acp_failed_owner_recovers_steer_admission_during_cancellation(
    acp_installation, concurrent_acp_profile, monkeypatch, committed,
):
    boot, db, work, agent_id = acp_installation
    (work / "hold-tail-response").touch()
    entered, release = asyncio.Event(), asyncio.Event()
    admit, commit = db.admit_client_submission, db.conn.commit
    admitting = None

    async def watch_admission(session_id, client_id, *args, **kwargs):
        nonlocal admitting
        if client_id == "waiting":
            assert kwargs["receipt"]["disposition"] == "steered"
            admitting = asyncio.current_task()
            if not committed:
                entered.set()
                await release.wait()
        return await admit(session_id, client_id, *args, **kwargs)

    async def hold_commit():
        await commit()
        if admitting is not None and db._write_owner is admitting:
            entered.set()
            await release.wait()

    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        owner = manager._session_owners[id(manager.get_session(sid))]
        monkeypatch.setattr(db, "admit_client_submission", watch_admission)
        monkeypatch.setattr(db.conn, "commit", hold_commit)
        sending = asyncio.create_task(_steer(manager, sid, "waiting", "Saved during failed admission"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            owner.task.cancel()
            await asyncio.sleep(0)
        finally:
            release.set()
        with pytest.raises(SessionOwnerUnavailable):
            await asyncio.wait_for(sending, 5)
        paused = (await _events(socket, lambda event: event.get("dispatch_state", {}).get("paused")))[-1]
        await manager.close_session_owners()
        assert not any("retained input" in blocker for blocker in manager.drain_blockers())
        saved = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        if committed:
            item, = saved
            assert item["client_request_id"] == "waiting"
            assert (item["execution"]["state"], item["execution"]["reason_code"],
                    item["execution"]["recoverable_input"]) == ("withdrawn", "session_owner_ended", True)
            await _events(socket, lambda event: (
                event.get("dispatch_state", {}).get("revision", 0) > paused["dispatch_state"]["revision"]
            ))
        else:
            assert saved == []
            assert (await client.get(f"/api/sessions/{sid}/submissions/waiting")).status_code == 404
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering tail-continues"]


@pytest.mark.parametrize(("cause", "state", "target", "cut"), [
    ("user", "withdrawn", "waiting", "commit"),
    ("shutdown", "shutdown", "waiting", "commit"),
    ("user", "withdrawn", "preparing", "commit"),
    ("shutdown", "shutdown", "preparing", "commit"),
    ("shutdown", "shutdown", "preparing", "commit-busy"),
    ("shutdown", "shutdown", "preparing", "rollback-busy"),
])
async def test_acp_failed_owner_recovers_unwritten_steer_cancellation(
    acp_installation, concurrent_acp_profile, monkeypatch, cause, state, target, cut,
):
    boot, db, work, agent_id = acp_installation
    preparing, release_preparation = asyncio.Event(), asyncio.Event()
    withdrawal_cut, release_withdrawal = asyncio.Event(), asyncio.Event()
    locked, lock_timed_out, unlock = asyncio.Event(), asyncio.Event(), asyncio.Event()
    capture, complete, commit = fork_helpers.capture_git_anchor, db.complete_client_submission, db.conn.commit
    fetch_one, transaction = Transaction.fetch_one, db.transaction
    withdraw_owner = None

    async def hold_preparation(*args, **kwargs):
        preparing.set()
        await release_preparation.wait()
        return await capture(*args, **kwargs)

    async def track_withdrawal(session_id, request_id, **kwargs):
        nonlocal withdraw_owner
        if request_id == cancelled_input.request_id and withdraw_owner is None:
            assert kwargs["state"] == "withdrawn" and kwargs["reason"] == state
            withdraw_owner = asyncio.current_task()
        return await complete(session_id, request_id, **kwargs)

    async def hold_commit():
        await commit()
        if withdraw_owner is not None and db._write_owner is withdraw_owner:
            withdrawal_cut.set()
            await release_withdrawal.wait()

    async def hold_withdrawal_update(tx, sql, parameters=()):
        row = await fetch_one(tx, sql, parameters)
        if (asyncio.current_task() is withdraw_owner
                and sql.startswith("UPDATE client_submissions AS i SET execution_state=CASE")):
            assert db.conn.in_transaction and row[0] == "withdrawn"
            withdrawal_cut.set()
            await release_withdrawal.wait()
        return row

    async def hold_storage_lock():
        async with transaction():
            locked.set()
            await unlock.wait()

    @asynccontextmanager
    async def bound_takeover_lock(*, write=True, **options):
        nonlocal holder
        contended = write and asyncio.current_task() is owner.state_cleanup and holder is None
        if contended:
            holder = asyncio.create_task(hold_storage_lock())
            await locked.wait()
            options["lock_timeout"] = .03
        try:
            async with transaction(write=write, **options) as tx:
                yield tx
        except DatabaseBusy:
            if contended:
                lock_timed_out.set()
            raise

    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-continues")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        owner = manager._session_owners[id(manager.get_session(sid))]
        monkeypatch.setattr(fork_helpers, "capture_git_anchor", hold_preparation)
        first = await _steer(manager, sid, "first", "First preparing")
        holder = None
        try:
            await asyncio.wait_for(preparing.wait(), 5)
            waiting = await _steer(manager, sid, "waiting", "Cancel before write")
            cancelled_input, other_input = (waiting, first) if target == "waiting" else (first, waiting)
            monkeypatch.setattr(db, "complete_client_submission", track_withdrawal)
            if cut == "rollback-busy":
                monkeypatch.setattr(Transaction, "fetch_one", hold_withdrawal_update)
            else:
                monkeypatch.setattr(db.conn, "commit", hold_commit)
            cancelling = asyncio.create_task(manager.cancel_request(sid, cancelled_input.request_id, cause=cause))
            await asyncio.wait_for(withdrawal_cut.wait(), 5)
            if cut.endswith("-busy"):
                monkeypatch.setattr(db, "transaction", bound_takeover_lock)
            owner.task.cancel()
            await asyncio.sleep(0)
            release_withdrawal.set()
            release_preparation.set()
            if cut.endswith("-busy"):
                await asyncio.wait_for(lock_timed_out.wait(), 5)
            paused = (await _events(socket, lambda event: event.get("dispatch_state", {}).get("paused")))[-1]
        finally:
            release_withdrawal.set()
            release_preparation.set()
            unlock.set()
            if holder is not None:
                await holder
        with pytest.raises(SessionOwnerUnavailable):
            await asyncio.wait_for(cancelling, 5)
        await manager.close_session_owners()

        other = await _complete(other_input)
        assert (other.state, other.request_id) == ("withdrawn", other_input.request_id)
        expected_reason = "session_owner_ended" if cut == "rollback-busy" else state
        expected_state = "withdrawn" if cut == "rollback-busy" else state
        saved = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        original, = [item for item in saved if item["request_id"] == cancelled_input.request_id]
        assert (original["execution"]["state"], original["execution"]["reason_code"],
                original["execution"]["recoverable_input"]) == ("withdrawn", expected_reason, True)
        completion = await _complete(cancelled_input)
        assert (completion.state, completion.reason, completion.request_id) == (
            expected_state, expected_reason, cancelled_input.request_id,
        )
        snapshot = manager.dispatch_snapshot(sid)
        assert snapshot["paused"] and snapshot["items"] == []
        assert snapshot["revision"] > paused["dispatch_state"]["revision"]
        await _events(socket, lambda event: event.get("dispatch_state") == snapshot)
        assert not any("retained input" in blocker for blocker in manager.drain_blockers())
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering tail-continues"]


async def test_acp_steer_input_uses_its_own_http_token_before_ack(
    acp_installation, concurrent_acp_profile, caplog, monkeypatch,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    caplog.set_level(logging.INFO, logger="server.harness.run")
    caplog.set_level(logging.INFO, logger="server.mcp_http")
    input_written = McpInputGate.input_written
    write = asyncio.StreamWriter.write
    registered_tokens = set()
    registered_before_write = []

    def record_registration(gate, owner, attempt, input_id, challenge=None):
        input_written(gate, owner, attempt, input_id, challenge)
        registered_tokens.add(gate.binding.challenge if challenge is None else challenge)

    def record_write(writer, data):
        if data.startswith(b'{"jsonrpc":"2.0",'):
            frame = json.loads(data)
            if frame.get("method") == "session/prompt":
                _, binding = frame["params"]["prompt"]
                _, _, value = binding["text"].partition("octopus_input_token=")
                token = value.split(".", 1)[0]
                registered_before_write.append(token in registered_tokens)
        write(writer, data)

    monkeypatch.setattr(McpInputGate, "input_written", record_registration)
    monkeypatch.setattr(asyncio.StreamWriter, "write", record_write)
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering input-tools")
            events = await _events(socket, lambda event: event["type"] == "assistant_delta")
            steer = await _steer(managers[0], sid, "steer", "Read the current list")
            async with asyncio.timeout(5):
                for key in ("main", "steer"):
                    while True:
                        proofs = (await db.get_client_submission(sid, key))["native_inputs"]
                        if any(proof["stop_reason"] == "end_turn" for proof in proofs):
                            break
                        await asyncio.sleep(.01)
            (work / "release-after-input-group").touch()
            events += await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert registered_before_write == [True, True]
        card = next(event for event in events if event["type"] == "subagent")
        detail = await client.get(f"/api/sessions/{sid}/native-details/{card['seq']}")
        assert detail.status_code == 200
        child_text = "".join(row["content"] for row in detail.json()["messages"] if row["type"] == "text")
        assert child_text == "Opening [redacted] steer [redacted]."
        wire = _wire(work)
        assert any(frame.get("distinct_steer_token") is True for frame in wire)
        assert {frame["mcp"]: frame["accepted"] for frame in wire if frame.get("mcp")} == {
            "steer before ACK": True, "opening still live": True,
            "opening after its ACK": True,
            "opening after both ACKs": True, "steer after both ACKs": True,
            "foreign challenge": False, "missing challenge": False,
        }
        messages = await db.load_messages(sid)
        saved_text = "".join(row["content"] for row in messages if row["role"] == "assistant" and row["type"] == "text")
        assert "Before [redacted] after." in saved_text
        assert "before [redacted] after." in caplog.text
        proof, = (await db.get_submission_for_request(sid, steer.request_id))["native_inputs"]
        assert (proof["state"], proof["stop_reason"], proof["write_order"]) == ("accepted", "end_turn", 1)
        audit = [line for line in caplog.messages if line.startswith("mcp/bg: input authorization")]
        assert [line.split(" input=", 1)[1].split(" tool=", 1)[0] for line in audit] == [
            f"{steer.request_id} purpose=steer",
            f"{proof['owner_request_id']} purpose=opening",
            f"{proof['owner_request_id']} purpose=opening",
            f"{proof['owner_request_id']} purpose=opening",
            f"{steer.request_id} purpose=steer",
        ]
        assert all(f" attempt={proof['attempt_id']} " in line and " source=" not in line for line in audit)


async def test_acp_http_input_authority_depends_on_whether_child_transport_is_isolated(
    acp_installation, concurrent_acp_profile, monkeypatch, caplog,
):
    boot, db, work, agent_id = acp_installation
    other_account, _ = await create_account(db, username="other-mcp-owner")
    (work / "hold-input-tools").touch()
    caplog.set_level(logging.INFO, logger="server.mcp_http")
    activate = HarnessRun.activate_mcp_steer
    challenges = []
    managers = []

    def capture(run, scope, input_id, challenge):
        activate(run, scope, input_id, challenge)
        challenges.append(challenge)

    monkeypatch.setattr(HarnessRun, "activate_mcp_steer", capture)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        isolated_sid = await _conversation(client, work, agent_id)
        manager = managers[0]
        await _send(socket, sid, "main", "fixture steering input-tools")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta" and frame["session_id"] == sid)
        steer = await _steer(manager, sid, "steer", "Read the current list")
        await _send(socket, isolated_sid, "independent", "fixture steering reservation")
        await _events(socket, lambda frame: frame["type"] == "assistant_delta" and frame["session_id"] == isolated_sid)
        try:
            async with asyncio.timeout(5):
                while not challenges:
                    await asyncio.sleep(.01)
            challenge, = challenges
            # A separately leased caller and one that inherits the root
            # transport model the two recipes without claiming CLI isolation.
            async with _ticket_tools(client, manager.get_session(isolated_sid)) as isolated:
                assert not (await isolated("list")).isError
                assert (await isolated("list", octopus_input_token=challenge)).isError
            chat = manager.get_session(sid)
            run = chat._run.backend
            other_scope = mint(sid, user_id=other_account["id"], run_lease_id=run.run_lease_id)
            wrong_owner = await client.post("/mcp/ask_agent/mcp", headers={"Authorization": f"Bearer {other_scope}"},
                                            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert wrong_owner.status_code == 401
            async with _ticket_tools(client, chat) as inherited:
                assert not (await inherited("list", octopus_input_token=challenge)).isError
                run.bind_turn_deadline(time.monotonic() - 1)
                expired = await inherited("list", octopus_input_token=challenge)
                assert expired.isError and "does not belong to an active permitted input" in str(expired.content)
            audit, = [line for line in caplog.messages if line.startswith("mcp/ask_agent: input authorization")
                      and f"input={steer.request_id} " in line]
            assert "purpose=steer" in audit and "source=" not in audit
        finally:
            await manager.interrupt(sid)
            await manager.interrupt(isolated_sid)


async def test_acp_stop_revokes_both_http_inputs_while_steer_drain_is_blocked(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    (work / "hold-input-tools").touch()
    write, activate = HarnessRun.write_steering_input, HarnessRun.activate_mcp_steer
    entered, release = asyncio.Event(), asyncio.Event()
    tokens = []
    managers = []

    def capture_token(run, scope, input_id, challenge):
        activate(run, scope, input_id, challenge)
        tokens.append(challenge)

    async def hold_steer_drain(run, scope, data, **kwargs):
        assert run._process is not None and run._process.stdin is not None
        with monkeypatch.context() as patch:
            async def hold():
                entered.set()
                await release.wait()

            patch.setattr(run._process.stdin, "drain", hold)
            await write(run, scope, data, **kwargs)

    monkeypatch.setattr(HarnessRun, "activate_mcp_steer", capture_token)
    monkeypatch.setattr(HarnessRun, "write_steering_input", hold_steer_drain)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering input-tools")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        chat = manager.get_session(sid)
        run = chat._run.backend
        bearer = mint(sid, user_id=chat.user_id, run_lease_id=run.run_lease_id, wiki_task_id=chat._run.wiki_task_id)
        scope = verify(bearer)
        gate = mcp_input_gate(scope)
        assert scope is not None and gate is not None
        await _steer(manager, sid, "steer", "Read the current list before Stop")
        stop = None
        try:
            await asyncio.wait_for(entered.wait(), 5)
            async with asyncio.timeout(5):
                while not any(frame.get("mcp") == "missing challenge" for frame in _wire(work)):
                    await asyncio.sleep(.01)
            calls = {frame["mcp"]: frame["accepted"] for frame in _wire(work) if "mcp" in frame}
            assert calls["steer before ACK"] and calls["opening still live"]
            stop = asyncio.create_task(manager.interrupt(sid))
            async with asyncio.timeout(5):
                while scope_is_live(scope):
                    await asyncio.sleep(.01)
            assert gate.sealed and not release.is_set() and len(tokens) == 1
            async with httpx.AsyncClient(headers={
                "Authorization": f"Bearer {bearer}",
                "Accept": "application/json, text/event-stream",
            }) as http:
                for token in (gate.binding.challenge, *tokens):
                    response = await http.post(str(client.base_url.join("/mcp/bg/mcp")), json={
                        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "list", "arguments": {gate.binding.field: token}},
                    })
                    assert response.status_code in {401, 403}
        finally:
            release.set()
            if stop is not None:
                assert await asyncio.wait_for(stop, 5)
        frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        proof, = (await db.get_client_submission(sid, "steer"))["native_inputs"]
        assert (proof["write_order"], proof["state"], proof["stop_reason"]) == (1, "accepted", "cancelled")
    async with boot():
        resumed = await db.get_client_submission(sid, "steer")
        assert resumed["native_inputs"] == [proof]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering input-tools", "Read the current list before Stop",
        ]


@pytest.mark.parametrize("scenario", ["lost", "disconnect", "eof"])
async def test_acp_steer_without_response_keeps_its_original_order_and_never_replays(
    acp_installation, concurrent_acp_profile, monkeypatch, scenario,
):
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 1)
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", f"fixture steering {scenario}")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            receipts = [await _steer(managers[0], sid, "first", "First correction")]
            await _events(socket, lambda event: event["type"] == "user_message" and event.get("content") == "First correction")
            if scenario == "disconnect":
                receipts.append(await _steer(managers[0], sid, "second", "Second correction"))
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "failed"
        if scenario == "lost":
            assert "timeout" in frames[-1]["code"]
        for receipt in receipts:
            assert (await _complete(receipt)).state == "unavailable"
            row = await db.get_submission_for_request(sid, receipt.request_id)
            assert row["execution_state"] == "unknown" and row["native_inputs"][0]["state"] == "unknown"
        wire = [frame["prompt"] for frame in _wire(work) if "prompt" in frame]
        expected = [f"fixture steering {scenario}", "First correction"]
        if scenario == "disconnect":
            expected.append("Second correction")
        assert wire == expected
        assert [message["content"] for message in await db.load_messages(sid) if message["role"] == "user"] == expected


@pytest.mark.parametrize(("scenario", "status", "state", "error_code", "answer"), [
    ("tail-error", "failed", "unknown", -32603, None),
    ("tail-rejected", "success", "rejected", -32601, "Original saved answer"),
    ("tail-rejected-empty", "success", "rejected", -32601, ""),
])
async def test_acp_tail_error_only_falls_back_when_the_method_was_rejected(
    acp_installation, concurrent_acp_profile, scenario, status, state, error_code, answer,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", f"fixture steering {scenario}")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            correction = await _steer(managers[0], sid, "correction", "Original correction")
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == status
        assert (frames[-1]["content"]["final_answer"] is not None) == (answer is not None)
        opening_request_id = frames[-1]["request_id"]
        if answer is not None:
            live = LiveReply(opening_request_id, backend=BACKEND)
            for event in prefix + frames:
                live.observe(event)
            assert live.missing is None and "".join(live.fragments).strip() == answer
            visible = await db.load_messages(sid)
            assert any("Unattributed text after A." in str(row["content"]) for row in visible)
        row = await db.get_submission_for_request(sid, correction.request_id)
        assert row["native_inputs"][0]["response_error_code"] == error_code
        assert row["native_inputs"][0]["state"] == state

    async with boot() as (client, _):
        projected = (await client.get(f"/api/sessions/{sid}/submissions/correction")).json()
        assert projected["execution"]["state"] == ("unknown" if state == "unknown" else "withdrawn")
        if answer is not None:
            restored = await db.read_session_result(sid, opening_request_id)
            assert restored.missing is None and restored.reply_text() == answer
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            f"fixture steering {scenario}", "Original correction",
        ]


@pytest.mark.parametrize(("response", "timing"), [
    (response, timing)
    for response in ("success", "method-error", "denied")
    for timing in ("authorize-first", "pending-at-rpc")
] + [("success", "after-rpc")])
async def test_acp_steer_response_and_http_authorization_settle_the_same_registered_input(
    acp_installation, concurrent_acp_profile, monkeypatch, caplog, response, timing,
):
    boot, db, work, agent_id = acp_installation
    entered, release, received, written = (asyncio.Event() for _ in range(4))
    managers, challenges = [], []
    activate, receive = HarnessRun.activate_mcp_steer, AntigravityDriver.receive_frame
    steer_rpc = None
    caplog.set_level(logging.INFO)

    def capture(run, scope, input_id, challenge):
        activate(run, scope, input_id, challenge)
        challenges.append(challenge)
        written.set()

    def observe(driver, run, frame, **kwargs):
        output = receive(driver, run, frame, **kwargs)
        if steer_rpc is not None and frame.get("id") == steer_rpc:
            received.set()
        return output

    monkeypatch.setattr(HarnessRun, "activate_mcp_steer", capture)
    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe)
    scenario = "tail-authorization" if response == "success" else "tail-authorization-rejected"
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", f"fixture steering marked {scenario}")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        correction = await _steer(manager, sid, "correction", "Original correction")
        await asyncio.wait_for(written.wait(), 5)
        chat = manager.get_session(sid)
        challenge, = challenges
        steer_rpc = (await db.get_client_submission(sid, "correction"))["native_inputs"][0]["rpc_id"]
        token = mint(sid, user_id=chat.user_id, run_lease_id=chat._run.backend.run_lease_id)
        gate = mcp_input_gate(verify(token))
        assert gate is not None
        authorize = gate.authorize

        async def wait_to_authorize():
            entered.set()
            await release.wait()
            if response == "denied":
                raise PermissionError
            await authorize()

        monkeypatch.setattr(gate, "authorize", wait_to_authorize)
        async with _ticket_tools(client, chat) as call:
            invalid = await call(f"unknown-{challenge}", octopus_input_token=challenge)
            assert invalid.isError and challenge not in invalid.model_dump_json()
            assert challenge not in caplog.text and not entered.is_set()
            if timing == "after-rpc":
                (work / "release-steer-response").touch()
                await asyncio.wait_for(received.wait(), 5)
                async with asyncio.timeout(5):
                    while (proof := (await db.get_client_submission(sid, "correction"))["native_inputs"][0])["stop_reason"] is None:
                        await asyncio.sleep(.01)
                assert (proof["state"], proof["stop_reason"]) == ("unknown", "end_turn")
            authorized = asyncio.create_task(call("list", octopus_input_token=challenge))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                if timing == "pending-at-rpc":
                    (work / "release-steer-response").touch()
                    await asyncio.wait_for(received.wait(), 5)
                    row = await db.get_client_submission(sid, "correction")
                    assert row["native_inputs"][0]["stop_reason"] is None
                    assert row["native_inputs"][0]["response_error_code"] is None
                release.set()
                assert (await authorized).isError == (response == "denied")
                (work / "release-steer-response").touch()
                await asyncio.wait_for(received.wait(), 5)
                if timing == "after-rpc":
                    async with asyncio.timeout(5):
                        while (await db.get_client_submission(sid, "correction"))["native_inputs"][0]["state"] != "accepted":
                            await asyncio.sleep(.01)
                if response == "denied":
                    async with asyncio.timeout(5):
                        while (await db.get_client_submission(sid, "correction"))["native_inputs"][0]["state"] != "rejected":
                            await asyncio.sleep(.01)
                    monkeypatch.setattr(gate, "authorize", authorize)
                    assert (await call("list", octopus_input_token=challenge)).isError
            finally:
                release.set()
                (work / "release-root-response").touch()
        frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == ("failed" if response == "method-error" else "success")
        proof, = (await db.get_submission_for_request(sid, correction.request_id))["native_inputs"]
        assert (proof["state"], proof["stop_reason"], proof["response_error_code"]) == {
            "success": ("accepted", "end_turn", None),
            "method-error": ("unknown", None, -32601),
            "denied": ("rejected", None, -32601),
        }[response]
        assert challenge not in caplog.text
        assessment = await db.read_resume_facts(sid, proof=AcpResumeInputProof())
        assert (assessment.risk is None) == (response != "method-error"), assessment


@pytest.mark.parametrize("reason", ["refusal", "max_tokens", "stop"])
async def test_acp_excluded_steer_preserves_opening_response_without_product_success(
    acp_installation, concurrent_acp_profile, reason,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", f"fixture steering tail-rejected-{reason}")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        await _steer(managers[0], sid, "correction", "Original correction")
        if reason == "stop":
            async with asyncio.timeout(5):
                while not any(frame.get("prompt") == "Original correction" for frame in _wire(work)):
                    await asyncio.sleep(.01)
            assert await managers[0].interrupt(sid)
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert terminal["content"]["status"] == ("interrupted" if reason == "stop" else "failed")
        opening, = (await db.get_client_submission(sid, "main"))["native_inputs"]
        assert (opening["state"], opening["stop_reason"]) == ("accepted", "end_turn" if reason == "stop" else reason)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None


async def test_acp_resume_rejects_exit_missing_its_rejected_steer_write(acp_installation, concurrent_acp_profile):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-rejected")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        steer = await _steer(managers[0], sid, "correction", "Original correction")
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        saved = next(row for row in await db.load_messages(sid) if row["type"] == "result")
        proof = saved["tool_input"]["acp_resume_exit"]
        assert terminal["content"]["status"] == "success"
        assert proof["steer_writes"] == {steer.request_id: 1} and "steer_tail" not in proof
        evidence, = (await db.get_submission_for_request(sid, steer.request_id))["native_inputs"]
        assert (evidence["state"], evidence["response_error_code"]) == ("rejected", -32601)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
        async with db.transaction(write=True) as tx:
            await tx.execute("UPDATE messages SET tool_input=json_remove(tool_input,'$.acp_resume_exit.steer_writes') "
                             "WHERE session_id=? AND terminal_request_id=?", (sid, terminal["request_id"]))
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "retirement_unconfirmed"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(":memory:")) as backup:
        source.backup(backup)
        with pytest.raises(RuntimeError, match="invalid ACP resume exit evidence"):
            verify_main(backup)


async def test_acp_stop_eof_excludes_steer_and_preserves_opening_response(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    entered, release, received, eof = (asyncio.Event() for _ in range(4))
    managers, challenges = [], []
    activate, receive = HarnessRun.activate_mcp_steer, AntigravityDriver.receive_frame
    original_eof = AntigravityDriver.connection_eof
    resolve = AntigravityDriver._resolve_steer_authorization

    def capture(run, scope, input_id, challenge):
        activate(run, scope, input_id, challenge)
        challenges.append(challenge)

    def observe(driver, run, frame, **kwargs):
        matched_steer = (driver._connection.generation, frame.get("id")) in driver._steers
        output = receive(driver, run, frame, **kwargs)
        if matched_steer and "error" in frame:
            received.set()
        return output

    async def let_eof_go_first(driver, run, correlation, steer, pending):
        await eof.wait()
        await resolve(driver, run, correlation, steer, pending)

    def close(driver, run, *, clean):
        output = original_eof(driver, run, clean=clean)
        eof.set()
        return output

    monkeypatch.setattr(HarnessRun, "activate_mcp_steer", capture)
    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe)
    monkeypatch.setattr(AntigravityDriver, "connection_eof", close)
    monkeypatch.setattr(AntigravityDriver, "_resolve_steer_authorization", let_eof_go_first)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering tail-authorization-eof")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        manager = managers[0]
        await _steer(manager, sid, "correction", "Only a reservation on the peer")
        async with asyncio.timeout(5):
            while not challenges:
                await asyncio.sleep(.01)
        chat = manager.get_session(sid)
        token = mint(sid, user_id=chat.user_id, run_lease_id=chat._run.backend.run_lease_id)
        gate = mcp_input_gate(verify(token))
        assert gate is not None
        authorize = gate.authorize

        async def wait_to_authorize():
            entered.set()
            await release.wait()
            await authorize()

        monkeypatch.setattr(gate, "authorize", wait_to_authorize)
        async with _ticket_tools(client, chat) as call:
            pending_call = asyncio.create_task(call("list", octopus_input_token=challenges[0]))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                (work / "release-steer-response").touch()
                await asyncio.wait_for(received.wait(), 5)
                (work / "release-root-response").touch()
                async with asyncio.timeout(5):
                    while (opening := (await db.get_client_submission(sid, "main"))["native_inputs"][0])["stop_reason"] is None:
                        await asyncio.sleep(.01)
                assert (opening["state"], opening["stop_reason"]) == ("unknown", "end_turn")
                assert await manager.interrupt(sid)
                await asyncio.wait_for(eof.wait(), 5)
                assert gate.sealed
            finally:
                release.set()
            assert (await pending_call).isError
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert terminal["content"]["status"] == "interrupted"
        opening, = (await db.get_client_submission(sid, "main"))["native_inputs"]
        steer, = (await db.get_client_submission(sid, "correction"))["native_inputs"]
        assert (opening["state"], opening["stop_reason"]) == ("accepted", "end_turn")
        assert (steer["state"], steer["response_error_code"]) == ("rejected", -32601)
        assert (await db.read_resume_facts(sid, proof=AcpResumeInputProof())).risk != "input_unconfirmed"


async def test_acp_clean_group_resumes_from_its_own_responses_after_backup(
    acp_installation, concurrent_acp_profile, tmp_path,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "main", "fixture steering marked resume-group")
        await _events(socket, lambda event: event["type"] == "assistant_delta")
        first = await _steer(managers[0], sid, "first", "First correction")
        async with asyncio.timeout(5):
            while not any(frame.get("mcp") == "group input 1" and frame["accepted"] for frame in _wire(work)):
                await asyncio.sleep(.01)
        last = await _steer(managers[0], sid, "last", "Last correction")
        terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        assert terminal["content"]["status"] == "success" and terminal["content"]["final_answer"] is None
        original = await db.get_client_submission(sid, "main")
        saved = next(row for row in await db.load_messages(sid) if row["type"] == "result")
        proof = saved["tool_input"]["acp_resume_exit"]
        assert proof["rpc_id"] == original["native_inputs"][0]["rpc_id"]
        assert (proof["steer_tail"]["input_id"], proof["steer_tail"]["write_order"]) == (last.request_id, 2)
        assert proof["steer_writes"] == {first.request_id: 1, last.request_id: 2}
        assert proof["observations_complete"] and proof["effects_settled"] and proof["host_dispatched"]
        first_rpc = (await db.get_submission_for_request(sid, first.request_id))["native_inputs"][0]["rpc_id"]
        exported = await client.get(f"/api/sessions/{sid}/message-export")
        assert exported.status_code == 200
        imported = await client.post("/api/sessions/import", json={
            "name": "Copied input group", "working_dir": str(work), "backend": BACKEND,
            "agent_id": agent_id, "typed_transcript": True, "messages": exported.json()["messages"],
        })
        assert imported.status_code == 201, imported.text
        copy_id = imported.json()["id"]
        assert await db.get_submission_for_request(copy_id, original["request_id"]) is None

    earlier_tail = proof["steer_tail"] | {"input_id": first.request_id, "rpc_id": first_rpc, "write_order": 1}
    mutations = [
        ("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].write_order',2) WHERE request_id=?",
         (first.request_id,), "invalid current native input evidence"),
        ("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].write_order',256) WHERE request_id=?",
         (first.request_id,), "invalid current native input evidence"),
        ("UPDATE client_submissions SET native_inputs='[]' WHERE request_id=?",
         (first.request_id,), "invalid ACP resume exit evidence"),
        ("UPDATE client_submissions SET native_inputs='[]' WHERE request_id=?",
         (last.request_id,), "invalid ACP resume exit evidence"),
        ("UPDATE client_submissions SET native_inputs='[]' WHERE request_id=?",
         (original["request_id"],), "invalid ACP resume exit evidence"),
        ("UPDATE client_submissions SET native_inputs=json_set(native_inputs,'$[0].state','rejected',"
         "'$[0].acceptance_source',NULL) WHERE request_id=?",
         (last.request_id,), "invalid ACP resume exit evidence"),
        ("UPDATE messages SET tool_input=json_set(tool_input,'$.acp_resume_exit.steer_tail',json(?)) "
         "WHERE session_id=? AND terminal_request_id=?",
         (json.dumps(earlier_tail), sid, original["request_id"]), "invalid ACP resume exit evidence"),
    ]
    deletions = [
        ("DELETE FROM client_submissions WHERE request_id=?", (original["request_id"],), "invalid ACP resume exit evidence"),
        ("DELETE FROM client_submissions WHERE request_id IN (?,?,?)",
         (original["request_id"], first.request_id, last.request_id), "invalid ACP resume exit evidence"),
    ]

    restore_path = tmp_path / "restored-group.sqlite"
    with closing(sqlite3.connect(work.parent / "product.sqlite")) as source, closing(sqlite3.connect(restore_path)) as target:
        source.backup(target)
        assert verify_main(target) == CURRENT_VERSION
        for statement, params, error in [*mutations, *deletions]:
            target.execute(statement, params)
            with pytest.raises(RuntimeError, match=error):
                verify_main(target)
            target.rollback()

    restored = Database(str(restore_path))
    await restored.initialize()
    try:
        assert (await restored.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is None
        async with boot(database=restored) as (_, address):
            events = await _turn(address, sid, "next", "fixture tools")
            assert events[-1]["content"]["status"] == "success"
            assert [row["description"] for row in await restored.list_bg_tasks_for_session(sid)] == ["current tool"]
        async with restored.transaction(write=False) as tx:
            inputs = await tx.fetch_all("SELECT request_id,native_inputs FROM client_submissions WHERE session_id=?", (sid,))
            fields = (await tx.fetch_one("SELECT tool_input FROM messages WHERE session_id=? AND terminal_request_id=?",
                                         (sid, original["request_id"])))[0]
        for statement, params, _ in mutations:
            async with restored.transaction(write=True) as tx:
                await tx.execute(statement, params)
            assert (await restored.read_resume_facts(sid, proof=AcpResumeInputProof())).risk is not None
            async with restored.transaction(write=True) as tx:
                await tx.execute_many("UPDATE client_submissions SET native_inputs=? WHERE request_id=?",
                                      [(raw, request) for request, raw in inputs])
                await tx.execute("UPDATE messages SET tool_input=? WHERE session_id=? AND terminal_request_id=?",
                                 (fields, sid, original["request_id"]))
        for statement, params, _ in deletions:
            async with restored.transaction(write=True) as tx:
                await tx.execute(statement, params)
            assert (await restored.read_resume_facts(sid, proof=AcpResumeInputProof())).risk == "input_unconfirmed"
    finally:
        await restored.close()


async def test_acp_last_unwritten_reservation_requeues_then_releases_terminal(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    reserved, release, main_responded = asyncio.Event(), asyncio.Event(), asyncio.Event()
    output_held, release_output, rejected = asyncio.Event(), asyncio.Event(), asyncio.Event()
    record, receive, emit = db.record_native_input, AntigravityDriver.receive_frame, HarnessRun.emit_event
    main_rpc = None

    async def hold_reservation(session, request, evidence, **kwargs):
        await record(session, request, evidence, **kwargs)
        if evidence.kind == "steer" and evidence.state == "unknown":
            reserved.set()
            await release.wait()
        elif evidence.kind == "steer" and evidence.state == "rejected":
            rejected.set()

    def observe_response(driver, run, frame, **kwargs):
        result = receive(driver, run, frame, **kwargs)
        if main_rpc is not None and frame.get("id") == main_rpc:
            main_responded.set()
        return result

    async def hold_output(run, event):
        if event.type == "tool_use" and (event.tool_use_id or "").endswith(":before-terminal"):
            output_held.set()
            await release_output.wait()
        await emit(run, event)

    monkeypatch.setattr(db, "record_native_input", hold_reservation)
    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe_response)
    monkeypatch.setattr(HarnessRun, "emit_event", hold_output)
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering reservation")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            main_rpc = (await db.get_client_submission(sid, "main"))["native_inputs"][0]["rpc_id"]
            withheld = await _steer(managers[0], sid, "steer", "Original order")
            try:
                await asyncio.wait_for(reserved.wait(), 3)
                (work / "release-steering").touch()
                await asyncio.wait_for(main_responded.wait(), 3)
                await asyncio.wait_for(output_held.wait(), 3)
                later = await managers[0].start_message(sid, "Later input", client_request_id="later", steerable=True)
                assert later.disposition == "accepted"
                release.set()
                await asyncio.wait_for(rejected.wait(), 3)
                assert withheld.completion is None
            finally:
                release.set()
                release_output.set()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert any(event["type"] == "tool_use" for event in frames)
        assert frames[-1]["content"]["status"] == "success"
        assert (await _complete(withheld)).outcome.status == "success"
        assert (await _complete(later)).outcome.status == "success"
        proofs = (await db.get_client_submission(sid, "steer"))["native_inputs"]
        assert [(proof["kind"], proof["state"]) for proof in proofs] == [("steer", "rejected"), ("start", "accepted")]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering reservation", "Original order", "Later input",
        ]


async def test_acp_pending_budget_and_required_output_under_subscriber_pressure(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    blocked, release = asyncio.Event(), asyncio.Event()
    provider_ended = asyncio.Event()
    emit_terminal = HarnessRun.emit_terminal

    async def observe_terminal(run, event):
        await emit_terminal(run, event)
        provider_ended.set()

    monkeypatch.setattr(HarnessRun, "emit_terminal", observe_terminal)

    def observe_manager(manager):
        managers.append(manager)
        broadcast = manager._broadcast

        async def slow_subscriber(data, *args, **kwargs):
            if data.get("type") == "user_message" and data.get("content") == "Correction 1":
                blocked.set()
                await release.wait()
            return await broadcast(data, *args, **kwargs)

        monkeypatch.setattr(manager, "_broadcast", slow_subscriber)

    async with boot(observe_manager) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering capacity")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            try:
                receipts = [await _steer(managers[0], sid, "first", "Correction 1")]
                await asyncio.wait_for(blocked.wait(), 3)
                for number in range(2, 9):
                    receipts.append(await _steer(managers[0], sid, f"correction-{number}", f"Correction {number}"))
                overflow = await managers[0].start_message(sid, "Queued overflow", client_request_id="overflow", steerable=True)
                assert overflow.disposition == "accepted"
                async with asyncio.timeout(5):
                    while len([frame for frame in _wire(work) if "prompt" in frame]) < 9:
                        await asyncio.sleep(.01)
                assert overflow.completion is None
                (work / "release-steering").touch()
                await asyncio.wait_for(provider_ended.wait(), 5)
            finally:
                release.set()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "success"
        assert any(frame["type"] == "tool_use" and frame["tool_use_id"].endswith(":after-preview") for frame in frames)
        for receipt in receipts:
            assert (await _complete(receipt)).state == "unavailable"
        assert (await _complete(overflow)).outcome.status == "success"
        messages = await db.load_messages(sid)
        assert [row["content"] for row in messages if row["role"] == "user"] == [
            "fixture steering capacity", *(f"Correction {n}" for n in range(1, 9)), "Queued overflow",
        ]


@pytest.mark.parametrize("timing", ["before pending", "after terminal", "owner failed"])
async def test_acp_explicit_rejection_preserves_receipt_and_restart_recovery(
    acp_installation, concurrent_acp_profile, monkeypatch, timing,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    provider_ended = asyncio.Event()
    write, emit, record_terminal = HarnessRun.write_steering_input, HarnessRun.emit_terminal, db.record_terminal
    complete = db.complete_client_submission
    writes = 0
    captured_run = None
    head = "a" * 40
    completion_failed = False

    async def capture_anchor(_working_dir, **_scope):
        return head, True, None

    async def observed_write(run, scope, data, **kwargs):
        nonlocal writes, captured_run, head
        await write(run, scope, data, **kwargs)
        writes += 1
        if writes == 2:
            captured_run = run
            head = "d" * 40
            if timing == "before pending":
                await asyncio.wait_for(provider_ended.wait(), 3)
                await _commit_acp_proof(db, run, sid, "second", "rejected")

    async def observed_terminal(run, event):
        await emit(run, event)
        provider_ended.set()

    async def record_with_late_proof(**message):
        restored = await record_terminal(**message)
        if timing != "before pending":
            assert captured_run is not None
            await _commit_acp_proof(db, captured_run, sid, "second", "rejected")
        return restored

    async def complete_with_owner_failure(session, request, **kwargs):
        nonlocal completion_failed
        state = await complete(session, request, **kwargs)
        if timing == "owner failed" and state == "withdrawn" and not completion_failed:
            completion_failed = True
            raise RuntimeError("Fixture Owner stops after the original steer completion commits")
        return state

    monkeypatch.setattr(HarnessRun, "write_steering_input", observed_write)
    monkeypatch.setattr(HarnessRun, "emit_terminal", observed_terminal)
    monkeypatch.setattr(db, "record_terminal", record_with_late_proof)
    monkeypatch.setattr(db, "complete_client_submission", complete_with_owner_failure)
    monkeypatch.setattr(fork_helpers, "capture_git_anchor", capture_anchor)
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            head = "b" * 40
            first = await _steer(managers[0], sid, "first", "Same correction")
            await _events(socket, lambda event: event["type"] == "user_message" and event.get("content") == "Same correction")
            head = "c" * 40
            second = await _steer(managers[0], sid, "second", "Same correction")
            events = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert events[-1]["content"]["status"] == "success"
        assert (await _complete(first)).state == "unavailable"
        completion = await _complete(second)
        assert completion.state == "withdrawn" and completion.outcome is None
        assert managers[0].session_owner_failed(sid) is (timing == "owner failed")
        first_row, second_row = [await db.get_client_submission(sid, key) for key in ("first", "second")]
        assert first_row["execution_owner"] == second_row["execution_owner"] == completion.request_id
        assert first_row["native_inputs"][0]["state"] == "unknown"
        assert second_row["execution_state"] == "withdrawn" and second_row["delivery_state"] == "none"
        assert second_row["native_inputs"][0]["state"] == "rejected"
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == [
            "fixture steering", "Same correction", "Same correction",
        ]
        assert [row["git_head"] for row in await db.load_messages(sid) if row["content"] == "Same correction"] == [
            "b" * 40, "c" * 40,
        ]
    async with boot() as (client, _):
        inputs = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        recovered = next(item["execution"] for item in inputs if item["client_request_id"] == "second")
        assert recovered["state"] == "withdrawn" and recovered["recoverable_input"]


async def test_acp_stop_keeps_independent_late_proofs_and_interrupted_outcome(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    emit = HarnessRun.emit_terminal

    async def observed_terminal(run, event):
        assert run.native_end_reason == "user_stop"
        await _commit_acp_proof(db, run, sid, "first", "rejected")
        await _commit_acp_proof(db, run, sid, "second", "accepted")
        await emit(run, event)

    monkeypatch.setattr(HarnessRun, "emit_terminal", observed_terminal)
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering marked stop")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            receipts = []
            for key in ("first", "second", "third"):
                receipts.append(await _steer(managers[0], sid, key, key))
                await _events(socket, lambda event, key=key: event["type"] == "user_message" and event.get("content") == key)
            await _stop(socket, sid, prefix)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        rejected, accepted, unknown = [await _complete(receipt) for receipt in receipts]
        assert (rejected.state, accepted.state, unknown.state) == ("withdrawn", "completed", "unavailable")
        assert accepted.outcome.status == "interrupted" and rejected.outcome is unknown.outcome is None
        assert [(await db.get_client_submission(sid, key))["native_inputs"][0]["state"]
                for key in ("main", "first", "second", "third")] == ["accepted", "rejected", "accepted", "unknown"]
        assert [frame["method"] for frame in _wire(work) if frame.get("method") == "session/cancel"] == ["session/cancel"]
        assert sum(row["type"] == "result" for row in await db.load_messages(sid)) == 1


@pytest.mark.parametrize("action", ["cancel input", "stop turn"])
async def test_acp_steer_claim_before_native_reservation_survives_cancellation(
    acp_installation, concurrent_acp_profile, monkeypatch, action,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    claimed, release = asyncio.Event(), asyncio.Event()
    capture = fork_helpers.capture_git_anchor

    async def hold_claim(*args, **kwargs):
        claimed.set()
        await release.wait()
        return await capture(*args, **kwargs)

    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering reservation")
            start = await _events(socket, lambda event: event["type"] == "assistant_delta")
            monkeypatch.setattr(fork_helpers, "capture_git_anchor", hold_claim)
            correction = await _steer(managers[0], sid, "correction", "Unwritten correction")
            try:
                await asyncio.wait_for(claimed.wait(), 3)
                assert (await db.get_client_submission(sid, "correction"))["execution_state"] == "running"
                if action == "cancel input":
                    assert await managers[0].cancel_request(sid, correction.request_id)
                    assert (await _complete(correction)).state == "withdrawn"
                    (work / "release-steering").touch()
                else:
                    await _stop(socket, sid, start)
                    await _events(socket, lambda event: event["type"] == "dispatch_state" and event["dispatch_state"]["paused"])
            finally:
                release.set()
            await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        row = await db.get_client_submission(sid, "correction")
        assert row["native_inputs"] == [] and row["delivery_state"] == "none"
        assert row["execution_state"] == ("withdrawn" if action == "cancel input" else "pending")
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering reservation"]


async def test_acp_stop_commits_observed_opening_proof_with_missing_steer_reply(
    acp_installation, concurrent_acp_profile,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering marked stop-missing")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            correction = await _steer(managers[0], sid, "correction", "Leave this ACK unanswered")
            await _events(socket, lambda event: event["type"] == "tool_use"
                          and event["tool_use_id"].endswith(":after-main-response"))
            await _stop(socket, sid, prefix)
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        assert (await _complete(correction)).state == "unavailable"
        main = await db.get_client_submission(sid, "main")
        steer = await db.get_client_submission(sid, "correction")
        assert (main["execution_state"], main["native_inputs"][0]["state"]) == ("done", "accepted")
        assert (steer["execution_state"], steer["native_inputs"][0]["state"]) == ("unknown", "unknown")


@pytest.mark.parametrize(("leave_other", "stop_first"), [(False, False), (True, False), (False, True)])
async def test_acp_failed_owner_with_unwritten_preparation_claim_releases_saved_input(
    acp_installation, concurrent_acp_profile, monkeypatch, leave_other, stop_first,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    claimed, release = asyncio.Event(), asyncio.Event()
    capture = fork_helpers.capture_git_anchor

    async def hold_claim(*args, **kwargs):
        claimed.set()
        await release.wait()
        return await capture(*args, **kwargs)

    async with boot(managers.append) as (client, address):
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering stop")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            monkeypatch.setattr(fork_helpers, "capture_git_anchor", hold_claim)
            correction = await _steer(manager, sid, "correction", "Recover the unwritten correction")
            try:
                await asyncio.wait_for(claimed.wait(), 3)
                before = await db.get_client_submission(sid, "correction")
                assert before["execution_state"] == "running" and before["native_inputs"] == []
                other = await manager.start_message(sid, "Keep other pending work") if leave_other else None
                if stop_first:
                    await _stop(socket, sid, prefix)
                    await _events(socket, lambda event: event["type"] == "dispatch_state"
                                  and event["dispatch_state"]["paused"])
                owner = manager._session_owners[id(manager.get_session(sid))]
                owner.task.cancel()
                await asyncio.gather(owner.task, return_exceptions=True)
                assert correction.completion is None
            finally:
                release.set()
            completion = await _complete(correction)
            await manager.close_session_owners()
            assert [item["request_id"] for item in manager.dispatch_snapshot(sid)["items"]] == (
                [other.request_id] if other is not None else []
            )
            assert any("retained input" in blocker for blocker in manager.drain_blockers()) is leave_other
        assert completion.state == "withdrawn" and completion.outcome is None
        saved = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        row = next(item for item in saved if item["client_request_id"] == "correction")
        assert row["execution"]["state"] == "withdrawn" and row["execution"]["recoverable_input"]
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering stop"]
    async with boot() as (client, _):
        saved = (await client.get(f"/api/sessions/{sid}/submissions/correction")).json()["execution"]
        assert saved["state"] == "withdrawn" and saved["recoverable_input"]


async def test_acp_failed_owner_waits_for_steer_writer_to_prove_it_never_sent(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    entered = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()

    async def hold_process_record(*args):
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            await release.wait()
            raise

    async with boot(managers.append) as (client, address):
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering stop")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            monkeypatch.setattr(db, "note_submission_process", hold_process_record)
            correction = await _steer(manager, sid, "correction", "Never reaches the native pipe")
            try:
                await asyncio.wait_for(entered.wait(), 3)
                manager._session_owners[id(manager.get_session(sid))].task.cancel()
                await asyncio.wait_for(cancelled.wait(), 3)
                assert correction.completion is None
            finally:
                release.set()
            completion = await _complete(correction)
        assert completion.state == "withdrawn" and completion.request_id == correction.request_id
        row = await db.get_client_submission(sid, "correction")
        assert (row["execution_state"], row["delivery_state"], row["native_inputs"]) == ("withdrawn", "none", [])
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering stop"]


async def test_acp_stop_keeps_nonoverlapping_main_proof_when_rejection_commit_is_held(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    reserved, release_reservation = asyncio.Event(), asyncio.Event()
    rejected, release_rejection = asyncio.Event(), asyncio.Event()
    root_replied, closed = asyncio.Event(), asyncio.Event()
    record = db.record_native_input
    receive, eof = AntigravityDriver.receive_frame, AntigravityDriver.connection_eof
    root_rpc = None

    async def hold_proofs(session, request, evidence, **kwargs):
        await record(session, request, evidence, **kwargs)
        if evidence.kind == "steer" and evidence.state == "unknown":
            reserved.set()
            await release_reservation.wait()
        elif evidence.kind == "steer" and evidence.state == "rejected":
            rejected.set()
            await release_rejection.wait()

    def observe_reply(driver, run, frame, **kwargs):
        output = receive(driver, run, frame, **kwargs)
        if root_rpc is not None and frame.get("id") == root_rpc:
            root_replied.set()
        return output

    def observe_eof(driver, run, *, clean):
        output = eof(driver, run, clean=clean)
        closed.set()
        return output

    monkeypatch.setattr(db, "record_native_input", hold_proofs)
    monkeypatch.setattr(AntigravityDriver, "receive_frame", observe_reply)
    monkeypatch.setattr(AntigravityDriver, "connection_eof", observe_eof)
    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering reservation")
            prefix = await _events(socket, lambda event: event["type"] == "assistant_delta")
            root_rpc = (await db.get_client_submission(sid, "main"))["native_inputs"][0]["rpc_id"]
            await _steer(managers[0], sid, "correction", "Unwritten reservation")
            try:
                await asyncio.wait_for(reserved.wait(), 3)
                (work / "release-steering").touch()
                await asyncio.wait_for(root_replied.wait(), 3)
                release_reservation.set()
                await asyncio.wait_for(rejected.wait(), 3)
                await _stop(socket, sid, prefix)
                await asyncio.wait_for(closed.wait(), 3)
            finally:
                release_reservation.set()
                release_rejection.set()
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        main = await db.get_client_submission(sid, "main")
        assert (main["execution_state"], main["native_inputs"][0]["state"]) == ("done", "accepted")
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["fixture steering reservation"]


async def test_acp_failed_owner_closes_pending_notices_after_retiring(
    acp_installation, concurrent_acp_profile, monkeypatch,
):
    boot, db, work, agent_id = acp_installation
    managers = []
    reentrant_close = asyncio.get_running_loop().create_future()

    def fail_recording(manager):
        managers.append(manager)
        persist = manager._persist_message

        async def fail_after_wire(session, message, **kwargs):
            if message.content == "Unrecordable after write":
                raise RuntimeError("Fixture Owner failed before recording its second correction")
            return await persist(session, message, **kwargs)

        async def close_from_final_notice(event):
            if reentrant_close.done() or event["type"] != "dispatch_state" or not event["dispatch_state"]["paused"]:
                return
            try:
                async with asyncio.timeout(.5):
                    await manager.close_session_owners()
            except (RuntimeError, TimeoutError) as error:
                reentrant_close.set_result(error)

        monkeypatch.setattr(manager, "_persist_message", fail_after_wire)
        manager.on_broadcast("reenter-failed-owner-closure", close_from_final_notice)

    async with boot(fail_recording) as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "main", "fixture steering stop")
            await _events(socket, lambda event: event["type"] == "assistant_delta")
            first = await _steer(managers[0], sid, "first", "First correction")
            await _events(socket, lambda event: event["type"] == "user_message" and event.get("content") == "First correction")
            before = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
            assert before[0]["execution"]["state"] == "running"
            revision = managers[0].dispatch_snapshot(sid)["revision"]
            second = await _steer(managers[0], sid, "second", "Unrecordable after write")
            for receipt in (first, second):
                assert (await _complete(receipt)).state == "unavailable"
            await _events(socket, lambda event: event["type"] == "dispatch_state"
                          and event["dispatch_state"]["paused"] and event["dispatch_state"]["revision"] > revision)
        assert managers[0].session_owner_failed(sid)
        error = await asyncio.wait_for(reentrant_close, 3)
        assert isinstance(error, RuntimeError) and "outside its subscribers" in str(error)
        notices = (await client.get(f"/api/sessions/{sid}/submissions")).json()["items"]
        assert {row["client_request_id"]: row["execution"]["state"] for row in notices} == {
            "first": "unknown", "second": "unknown",
        }
        assert not [row for row in await db.load_messages(sid) if row["type"] == "result"]


@pytest.mark.parametrize("phase", ["before", "commit"])
async def test_stop_during_acp_reservation_leaves_prompt_unsent(acp_installation, monkeypatch, phase):
    boot, db, work, agent_id = acp_installation
    record, commit = db.record_native_input, db.conn.commit
    entered, release = asyncio.Event(), asyncio.Event()
    writer = None
    managers = []

    async def watch_reservation(session, request, evidence, **kwargs):
        nonlocal writer
        if writer is None and evidence.state == "unknown":
            writer = asyncio.current_task()
            if phase == "before":
                entered.set()
                await release.wait()
        await record(session, request, evidence, **kwargs)

    async def gated_commit():
        target = phase == "commit" and writer is not None and db._write_owner is writer and not entered.is_set()
        await commit()
        if target:
            entered.set()
            await release.wait()

    async with boot(managers.append) as (client, address):
        sid = await _conversation(client, work, agent_id)
        assert (await _turn(address, sid, "first", "Hello"))[-1]["content"]["status"] == "success"
        monkeypatch.setattr(db, "record_native_input", watch_reservation)
        monkeypatch.setattr(db.conn, "commit", gated_commit)
        async with connect(address) as socket:
            await _send(socket, sid, "stop-before-write", "Must stay unsent")
            stop = None
            try:
                await asyncio.wait_for(entered.wait(), 3)
                # Exercise the Owner's Stop after ingress authorization. WS
                # token revalidation itself waits for the database writer.
                stop = asyncio.create_task(managers[0].interrupt(sid))
                assert writer is not None
                async with asyncio.timeout(3):
                    while not writer.cancelling():
                        await asyncio.sleep(.01)
            finally:
                release.set()
                if stop is not None:
                    assert await stop
            frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert frames[-1]["content"]["status"] == "interrupted"
        assert [frame["prompt"] for frame in _wire(work) if "prompt" in frame] == ["Hello"]
        proof, = (await db.get_client_submission(sid, "stop-before-write"))["native_inputs"]
        assert proof["state"] == ("rejected" if phase == "commit" else "not_sent")
        assert proof["acceptance_source"] is None
        frames = await _turn(address, sid, "after-stop", "fixture tools")
        assert frames[-1]["content"]["status"] == "success"
        assert [call["accepted"] for call in _wire(work) if "mcp" in call] == [False, False, True]


async def test_uncertain_native_history_preserves_tool_gate_after_repeated_restart(acp_installation):
    boot, db, work, agent_id = acp_installation
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "conflict", "fixture executor RPC error")
        assert frames[-1]["content"]["status"] == "failed", frames
        proof, = (await db.get_client_submission(sid, "conflict"))["native_inputs"]
        assert proof["state"] == "unknown" and proof["acceptance_source"] is None and proof["rpc_id"]
    async with boot() as (_, address):
        assert (await _turn(address, sid, "retry-text", "Only text"))[-1]["content"]["status"] == "success"
    async with boot() as (_, address):
        frames = await _turn(address, sid, "replay", "fixture old tools")
        assert frames[-1]["content"]["status"] == "success", frames
        assert [call["accepted"] for call in _wire(work) if "mcp" in call] == [False, False]
        assert not await db.list_bg_tasks_for_session(sid)
        results = [frame for frame in frames if frame["type"] == "tool_result"]
        assert len(results) == 2 and all(frame["runtime_metadata"]["receipt"] is None for frame in results)


async def test_acp_rejects_colliding_mounted_tools_before_writing_prompt(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    list_tools = mcp_http.mounted_tool_names

    async def inventory(url):
        if url.endswith("/mcp/ask/mcp"):
            return ("agent_shared",)
        if url.endswith("/mcp/ask_agent/mcp"):
            return ("shared",)
        return await list_tools(url)

    monkeypatch.setattr(mcp_http, "mounted_tool_names", inventory)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        frames = await _turn(address, sid, "collision", "Cannot execute with ambiguous tools")
        assert frames[-1]["content"]["status"] == "failed", frames[-1]
        assert "Ambiguous Antigravity MCP tool name: mcp_ask_agent_shared" in frames[-1]["content"]["message"]
        proof, = (await db.get_client_submission(sid, "collision"))["native_inputs"]
        assert proof["state"] == "not_sent" and proof["rpc_id"] is None
    assert not any(frame.get("method") == "session/prompt" for frame in _wire(work))


async def test_stop_between_authenticated_http_mcp_request_and_dispatch_prevents_effect(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    original = db.require_run_authority
    entered, release = asyncio.Event(), asyncio.Event()
    tool_scope = None

    async def authorize(*args):
        nonlocal tool_scope
        await original(*args)
        if (scope := current_scope()) is not None and scope.run_lease_id is not None:
            tool_scope = scope
            entered.set()
            await release.wait()

    monkeypatch.setattr(db, "require_run_authority", authorize)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        async with connect(address) as socket:
            await _send(socket, sid, "mcp-stop", "fixture tools")
            try:
                frames = await _events(socket, lambda event: event["type"] == "attempt_started")
                await asyncio.wait_for(entered.wait(), 5)
                assert tool_scope is not None and scope_is_live(tool_scope)
                await _stop(socket, sid, frames)
                async with asyncio.timeout(5):
                    while scope_is_live(tool_scope):
                        await asyncio.sleep(0)
            finally:
                release.set()
            suffix = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert suffix[-1]["content"]["status"] == "interrupted"
        assert not await db.list_bg_tasks_for_session(sid)
        assert all(not (event.get("runtime_metadata") or {}).get("receipt") for event in suffix)


async def test_acp_eof_closes_mcp_admission_before_awaiting_trailing_output(acp_installation, monkeypatch):
    boot, db, work, agent_id = acp_installation
    authorize, deliver = db.require_run_authority, HarnessRun._deliver_output
    authorization_entered, release_tool = asyncio.Event(), asyncio.Event()
    trailing_output, release_tail = asyncio.Event(), asyncio.Event()
    tool_scope = None

    async def hold_tool(*args):
        nonlocal tool_scope
        await authorize(*args)
        if (scope := current_scope()) is not None and scope.run_lease_id is not None:
            tool_scope = scope
            authorization_entered.set()
            await release_tool.wait()

    async def hold_tail(run, output, context):
        if any(event.type == "text" and event.content == "Text held through EOF" for event in output.events):
            assert context is not None
            trailing_output.set()
            await release_tail.wait()
        await deliver(run, output, context)

    monkeypatch.setattr(db, "require_run_authority", hold_tool)
    monkeypatch.setattr(HarnessRun, "_deliver_output", hold_tail)
    async with boot() as (client, address):
        sid = await _conversation(client, work, agent_id)
        turn = asyncio.create_task(_turn(address, sid, "mcp-eof", "fixture tool at EOF"))
        try:
            await asyncio.wait_for(authorization_entered.wait(), 5)
            assert tool_scope is not None and scope_is_live(tool_scope)
            (work / "close-mcp-stdout").touch()
            await asyncio.wait_for(trailing_output.wait(), 5)
            release_tool.set()
            async with asyncio.timeout(5):
                while (call := next((entry for entry in _wire(work) if entry.get("mcp") == "tool at EOF"), None)) is None:
                    await asyncio.sleep(.01)
            assert not call["accepted"]
            assert not scope_is_live(tool_scope)
            assert await db.list_bg_tasks_for_session(sid) == []
        finally:
            release_tool.set()
            release_tail.set()
            await turn
        frames = turn.result()
        assert frames[-1]["content"]["status"] == "failed"
        assert any(event["type"] == "assistant_text" and event["content"] == "Text held through EOF" for event in frames)


@pytest.mark.parametrize(("operation", "reservation_committed"), [
    ("cancel", False), ("cancel", True), ("archive", False), ("delete", False),
])
async def test_schedule_stop_respects_the_acp_send_reservation(
    acp_installation, monkeypatch, operation, reservation_committed,
):
    from functools import partial

    from fastapi import FastAPI

    from server.routers import schedules as schedule_routes
    from server.scheduler import ScheduleRunner
    from tests.schedule_support import dispatch_schedule, save_schedule

    boot, db, work, agent_id = acp_installation
    managers = []
    reserved, proceed, stopping, allow_exit = (asyncio.Event() for _ in range(4))
    withdrawing, allow_withdrawal, busy = (asyncio.Event() for _ in range(3))
    process = None
    record, stop_process = db.record_native_input, HarnessRun._stop_process
    withdraw = db.withdraw_unsent_schedule_input

    async def hold_at_reservation(session_id, request_id, evidence, **options):
        nonlocal process
        if evidence.kind == "start" and evidence.state == "unknown":
            process = options["process_group"]
            if reservation_committed:
                await record(session_id, request_id, evidence, **options)
            reserved.set()
            await proceed.wait()
            if reservation_committed:
                return
        return await record(session_id, request_id, evidence, **options)

    async def hold_original_exit(run):
        if process is not None and run.process_group_id == process:
            stopping.set()
            await allow_exit.wait()
        await stop_process(run)

    async def hold_first_withdrawal(*args, **kwargs):
        if withdrawing.is_set():
            return await withdraw(*args, **kwargs)
        withdrawing.set()
        await allow_withdrawal.wait()
        try:
            return await withdraw(*args, **kwargs)
        except DatabaseBusy:
            busy.set()
            raise

    monkeypatch.setattr(db, "record_native_input", hold_at_reservation)
    monkeypatch.setattr(HarnessRun, "_stop_process", hold_original_exit)
    if operation != "cancel":
        monkeypatch.setattr(db, "withdraw_unsent_schedule_input", hold_first_withdrawal)
    async with boot(managers.append) as (client, _address):
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        runner = ScheduleRunner(manager, db)
        schedule_id = "acp-cancel-before-prompt"
        await save_schedule(db, schedule_id=schedule_id, agent_id=agent_id, name="Scheduled work", prompt="Run schedule",
                            interval_seconds=3600, origin_session_id=sid, created_at="2026-01-01T00:00:00+00:00")
        api = FastAPI()
        api.include_router(schedule_routes.router)
        api.dependency_overrides[get_session_manager] = lambda: manager
        monkeypatch.setattr(schedule_routes, "_db", db)
        monkeypatch.setattr(schedule_routes, "_runner", runner)
        firing = asyncio.create_task(dispatch_schedule(runner, schedule_id))
        click = None
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://schedule",
                                         headers=client.headers) as schedules:
                await asyncio.wait_for(reserved.wait(), 5)
                assert process is not None and group_exists(process)
                active, = (await schedules.get("/api/schedules")).json()
                if operation == "cancel":
                    click = asyncio.create_task(schedules.post(f"/api/schedules/{schedule_id}/active-fire/cancel", json={
                        "fire_id": active["active_fire_id"], "request_id": active["active_request_id"],
                    }))
                else:
                    if operation == "archive":
                        click = asyncio.create_task(client.post(f"/api/sessions/{sid}/archive?replace=false"))
                    else:
                        click = asyncio.create_task(client.delete(f"/api/sessions/{sid}"))
                    await asyncio.wait_for(withdrawing.wait(), 3)
                    async with db.transaction(write=True):
                        with monkeypatch.context() as contention:
                            contention.setattr(db, "transaction", partial(db.transaction, lock_timeout=0.05))
                            allow_withdrawal.set()
                            await asyncio.wait_for(busy.wait(), 3)
                await asyncio.wait_for(stopping.wait(), 5)
                if operation != "cancel":
                    await asyncio.wait_for(asyncio.shield(firing), 3)
                    owner = manager._session_owners[id(manager.sessions[sid])]
                    assert not owner.failed and not click.done()
                    original = await db.get_submission_for_request(sid, active["active_request_id"])
                    reason = "archived" if operation == "archive" else "deleted"
                    assert (original["execution_state"], original["reason_code"]) == ("withdrawn", reason)
                    allow_exit.set()
                elif reservation_committed:
                    pending, = (await schedules.get("/api/schedules")).json()
                    assert pending["active_fire_id"] == active["active_fire_id"]
                    assert not click.done()
                    allow_exit.set()
                response = await asyncio.wait_for(asyncio.shield(click), 3)
                assert response.status_code == 204, response.text
                await asyncio.wait_for(asyncio.shield(firing), 3)
                snapshot, = (await schedules.get("/api/schedules")).json()
                assert snapshot["active_fire_id"] is None
                assert snapshot["last_completed_fire_id"] == active["active_fire_id"]
                if operation == "cancel":
                    assert snapshot["last_run_outcome"] == snapshot["last_run_reason"] == "cancelled_before_start"
                else:
                    assert snapshot["last_run_outcome"] == "withdrawn" and snapshot["last_run_reason"] == reason
                    assert snapshot["last_completed_at"] == original["withdrawn_at"]
                    assert snapshot["last_run_session_available"] is (operation == "archive")
                assert snapshot["last_completed_at"] is not None and snapshot["last_run_session_id"] == sid
                if operation == "cancel" and not reservation_committed:
                    assert group_exists(process)
                assert not any(frame.get("method") == "session/prompt" for frame in _wire(work))
        finally:
            allow_withdrawal.set()
            allow_exit.set()
            proceed.set()
            if click is not None:
                await asyncio.wait_for(asyncio.gather(click, return_exceptions=True), 5)
            await asyncio.wait_for(firing, 5)
            await manager.await_session_execution(sid, timeout=5)
            await runner.shutdown()
        assert not group_exists(process)
        assert not any(frame.get("method") == "session/prompt" for frame in _wire(work))


async def test_acp_silence_expires_using_the_limit_captured_before_child_progress(acp_installation, monkeypatch):
    from server import monitor

    observations = []
    monkeypatch.setattr(monitor, "record", observations.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 1)
    boot, _, work, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (client, address), connect(address) as socket:
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "child-deadline", "fixture child activity deadline after root")
        try:
            await _events(socket, lambda event: event.get("task_id") == "deadline-child")
            monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 0)
            await asyncio.sleep(.55)
            (work / "release-child-progress").touch()
            await _events(socket, lambda event: event.get("tool") == "investigate")
            await asyncio.sleep(.55)
            detail = (await client.get(f"/api/sessions/{sid}")).json()
            assert detail["status"] == "running"
            async with asyncio.timeout(2.5):
                frames = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
            assert frames[-1]["content"]["status"] == "failed"
            assert frames[-1]["content"]["code"] == "turn_timeout"
            assert "1s" in frames[-1]["content"]["message"]
            await managers[0].await_session_execution(sid)
            metric, = [event for event in observations if event.kind == "antigravity_attempt" and event.session_id == sid]
            assert metric.ok is False and metric.error_code == "turn_timeout"
            assert metric.detail["idle_policy_source"] == "global"
            assert metric.detail["idle_limit_ms"] == 1000
            assert metric.detail["end_reason"] == "idle"
            assert metric.detail["last_activity_scope"] == "child"
            assert metric.detail["acp_session_observed"] and metric.detail["acp_child_observation_enabled"]
        finally:
            (work / "finish-activity-fixture").touch()


@pytest.mark.parametrize("stop_while_recording", [False, True])
async def test_acp_warning_tracks_quiet_windows_after_the_main_reply(acp_installation, monkeypatch, stop_while_recording):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    harness = get_harness(BACKEND)
    monkeypatch.setattr(harness, "profile", replace(harness.profile, idle_timeout_seconds=4, idle_warning_seconds=1))
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", None)
    boot, _, work, agent_id = acp_installation
    managers = []
    parsed_progress = asyncio.Event()
    receive = AntigravityDriver._receive_update

    def observe_progress(driver, io, params, **options):
        output = receive(driver, io, params, **options)
        if output.activity and params["update"].get("toolCallId") == "investigate":
            parsed_progress.set()
        return output

    monkeypatch.setattr(AntigravityDriver, "_receive_update", observe_progress)

    def warning(frame):
        return (frame.get("dispatch_state") or {}).get("idle_warning")

    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "quiet-windows", "fixture child activity deadline after root")

        @asynccontextmanager
        async def hold_owner(owner):
            read_context = manager._read_context_owned
            reading, release = asyncio.Event(), asyncio.Event()

            async def hold_context(session):
                reading.set()
                await release.wait()
                return await read_context(session)

            with monkeypatch.context() as patch:
                patch.setattr(manager, "_read_context_owned", hold_context)
                owner.refresh_context()
                try:
                    await asyncio.wait_for(reading.wait(), 3)
                    yield
                finally:
                    release.set()

        try:
            prefix = await _events(socket, warning)
            first = warning(prefix[-1])
            assert first == {
                "attempt_id": next(frame["attempt_id"] for frame in prefix if frame["type"] == "attempt_started"),
                "after_seconds": 1, "in_flight": "Child · Fixture investigator",
            }
            snapshot = (await client.get(f"/api/sessions/{sid}")).json()
            assert snapshot["dispatch_state"]["idle_warning"] == first
            assert all(row["type"] != "notice" for row in snapshot["messages"])
            owner = manager._session_owners[id(manager.get_session(sid))]
            async with hold_owner(owner):
                (work / "release-child-progress").touch()
                await asyncio.wait_for(parsed_progress.wait(), 3)
                admitted = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
                assert admitted["revision"] > snapshot["dispatch_state"]["revision"]
                assert admitted.get("idle_warning") is None
                async with asyncio.timeout(1):
                    cleared = await _events(socket, lambda frame: frame.get("dispatch_state") == admitted)
            (work / "release-child-noise").touch()
            second = await _events(socket, warning)
            assert warning(second[-1]) == {**first, "in_flight": "Tool · investigate"}
            revisions = [frame["dispatch_state"]["revision"] for frame in (prefix[-1], cleared[-1], second[-1])]
            assert revisions[0] < revisions[1] < revisions[2]
            if stop_while_recording:
                stopping = None
                try:
                    async with hold_owner(owner):
                        stopping = asyncio.create_task(manager.interrupt(sid))
                        async with asyncio.timeout(3):
                            while not owner.stop_waiting:
                                await asyncio.sleep(0)
                        sealed = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
                        assert sealed["revision"] > revisions[2]
                        assert sealed.get("idle_warning") is None
                        async with asyncio.timeout(1):
                            await _events(socket, lambda frame: frame.get("dispatch_state") == sealed)
                finally:
                    if stopping is not None:
                        assert await asyncio.wait_for(stopping, 3)
        finally:
            (work / "finish-activity-fixture").touch()
        terminal = await _events(socket, lambda event: event["type"] == "result" and event.get("terminal"))
        assert terminal[-1]["content"]["status"] == ("interrupted" if stop_while_recording else "success")
        assert not (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"].get("idle_warning")


@pytest.mark.parametrize("operation", ["admit", "withdraw"])
async def test_acp_warning_clear_uses_confirmed_dispatch_while_storage_waits(
    acp_installation, acp_deadline_clock, monkeypatch, operation,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    harness = get_harness(BACKEND)
    monkeypatch.setattr(harness, "profile", replace(harness.profile, idle_timeout_seconds=20, idle_warning_seconds=5))
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", None)
    boot, db, work, agent_id = acp_installation
    managers = []
    saving, release_save = asyncio.Event(), asyncio.Event()
    querying, release_query = asyncio.Event(), asyncio.Event()

    async with boot(managers.append, with_applications=True) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "quiet-original", "fixture child activity deadline after root")
        await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        owner = manager._session_owners[id(manager.get_session(sid))]
        queued = None
        if operation == "withdraw":
            queued = await manager.start_message(sid, "Wait in queue")
            await _events(socket, lambda frame: frame.get("type") == "queued" and frame.get("request_id") == queued.request_id)

        acp_deadline_clock.offset = 6
        owner.wake()
        before = (await _events(socket, lambda frame: (frame.get("dispatch_state") or {}).get("idle_warning")))[-1]["dispatch_state"]
        query = db.get_applications_for_session

        async def gate_app_query(*args, **kwargs):
            querying.set()
            await release_query.wait()
            return await query(*args, **kwargs)

        monkeypatch.setattr(db, "get_applications_for_session", gate_app_query)

        def gate(method):
            async def gated(*args, **kwargs):
                saving.set()
                await release_save.wait()
                if operation == "withdraw":
                    raise DatabaseBusy("Fixture held the withdrawal before commit")
                return await method(*args, **kwargs)
            return gated

        if operation == "admit":
            monkeypatch.setattr(db, "admit_client_submission", gate(db.admit_client_submission))
            change = asyncio.create_task(manager.start_message(sid, "New queued input"))
        else:
            monkeypatch.setattr(owner.runtime, "_persist_completion", gate(owner.runtime._persist_completion))
            change = asyncio.create_task(manager.cancel_request(sid, queued.request_id))
        try:
            await asyncio.wait_for(saving.wait(), 3)
            (work / "release-child-progress").touch()
            async with asyncio.timeout(2):
                while (snapshot := manager.dispatch_snapshot(sid)).get("idle_warning"):
                    await asyncio.sleep(.01)
            assert snapshot["revision"] > before["revision"]
            assert snapshot["items"] == before["items"]
            assert (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"] == snapshot
            async with asyncio.timeout(1):
                cleared = await _events(socket, lambda frame: frame.get("dispatch_state") == snapshot)
            assert "_dispatch_observation" not in cleared[-1]
            assert not querying.is_set()
            if operation == "withdraw":
                assert not queued._completion.done()
        finally:
            release_query.set()
            release_save.set()
            (work / "finish-activity-fixture").touch()
            if operation == "withdraw":
                with pytest.raises(SessionOwnerUnavailable, match="before confirming"):
                    await change
            else:
                queued = await change
        if operation == "admit":
            frames = await _events(socket, lambda frame: frame.get("type") == "queued" and frame.get("request_id") == queued.request_id)
            admitted = frames[-1]["dispatch_state"]
            assert querying.is_set()
            assert admitted["revision"] > snapshot["revision"]
            assert not admitted.get("idle_warning")
            assert [item["request_id"] for item in admitted["items"]] == [queued.request_id]


@pytest.mark.parametrize("blocked", ["second_withdrawal", "application_publication", "interleaved_queue", "rest_reconnect"])
async def test_acp_reminder_respects_durable_queue_and_visible_clearance(
    acp_installation, acp_deadline_clock, monkeypatch, blocked,
):
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    harness = get_harness(BACKEND)
    monkeypatch.setattr(harness, "profile", replace(harness.profile, idle_timeout_seconds=25, idle_warning_seconds=5))
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", None)
    boot, db, work, agent_id = acp_installation
    entered, release = asyncio.Event(), asyncio.Event()
    managers = []
    async with boot(managers.append, with_applications=True) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "warning-before-blocked-dispatch", "fixture child activity deadline after root")
        await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        owner = manager._session_owners[id(manager.get_session(sid))]
        acp_deadline_clock.offset = 6
        owner.wake()
        first = await _events(socket, lambda frame: (frame.get("dispatch_state") or {}).get("idle_warning"))

        async def wait_snapshot(*, warning, after=0):
            async with asyncio.timeout(3):
                while True:
                    snapshot = manager.dispatch_snapshot(sid)
                    if snapshot["revision"] > after and bool(snapshot.get("idle_warning")) == warning:
                        return snapshot
                    await asyncio.sleep(.01)

        reset = None
        try:
            if blocked == "second_withdrawal":
                q1 = await manager.start_message(sid, "First queued input")
                await _events(socket, lambda frame: frame.get("type") == "queued" and frame.get("request_id") == q1.request_id)
                q2 = await manager.start_message(sid, "Second queued input")
                await _events(socket, lambda frame: frame.get("type") == "queued" and frame.get("request_id") == q2.request_id)
                persist = owner.runtime._persist_completion

                async def gate_withdrawal(completion, *args, **kwargs):
                    if completion.input_request_id == q2.request_id:
                        entered.set()
                        await release.wait()
                    return await persist(completion, *args, **kwargs)

                monkeypatch.setattr(owner.runtime, "_persist_completion", gate_withdrawal)
                reset = asyncio.create_task(client.post(f"/api/sessions/{sid}/reset"))
            else:
                query = db.get_applications_for_session

                async def gate_query(*args, **kwargs):
                    entered.set()
                    await release.wait()
                    return await query(*args, **kwargs)

                monkeypatch.setattr(db, "get_applications_for_session", gate_query)
                await manager.start_message(sid, "Queued publication before clearance")
            await asyncio.wait_for(entered.wait(), 3)
            (work / "release-child-progress").touch()
            clear = await wait_snapshot(warning=False)
            assert clear["revision"] > first[-1]["dispatch_state"]["revision"]
            if reset is not None:
                first_input = await db.get_submission_for_request(sid, q1.request_id)
                second_input = await db.get_submission_for_request(sid, q2.request_id)
                assert first_input["execution_state"] == "withdrawn"
                assert second_input["execution_state"] == "pending"
                assert q1._completion.done() and not q2._completion.done()
                assert [item["request_id"] for item in clear["items"]] == [q2.request_id]
                assert (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"] == clear
                await _events(socket, lambda frame: frame.get("dispatch_state") == clear)
            else:
                acp_deadline_clock.offset = 12
                owner.wake()
                warning = await wait_snapshot(warning=True, after=clear["revision"])
                if blocked == "interleaved_queue":
                    queued = await manager.start_message(sid, "A queue frame that carries the second warning")
                    async with asyncio.timeout(3):
                        while (queued_frame := next((
                            item.event for item, _ in owner.publisher._entries
                            if item.event["type"] == "queued" and item.event["request_id"] == queued.request_id
                        ), None)) is None:
                            await asyncio.sleep(.01)
                    assert queued_frame["dispatch_state"]["idle_warning"] == warning["idle_warning"]
                    (work / "release-second-child-progress").touch()
                    second_clear = await wait_snapshot(warning=False, after=queued_frame["dispatch_state"]["revision"])
                    assert (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"] == second_clear
                if blocked == "rest_reconnect":
                    async with connect(address) as reconnect:
                        detail = (await client.get(f"/api/sessions/{sid}")).json()
                        assert detail["dispatch_state"] == warning
                        (work / "release-second-child-progress").touch()
                        second_clear = await wait_snapshot(warning=False, after=warning["revision"])
                        acp_deadline_clock.offset = 18
                        owner.wake()
                        warning = await wait_snapshot(warning=True, after=second_clear["revision"])
                        release.set()
                        frames = await _events(reconnect, lambda frame: frame.get("dispatch_state") == warning)
                        states = [frame["dispatch_state"] for frame in frames if "dispatch_state" in frame]
                        assert second_clear in states[:-1]
                if blocked == "interleaved_queue":
                    acp_deadline_clock.offset = 18
                    owner.wake()
                    warning = await wait_snapshot(warning=True, after=second_clear["revision"])
                release.set()
                frames = await _events(socket, lambda frame: frame.get("dispatch_state") == warning)
                snapshots = [frame["dispatch_state"] for frame in frames if "dispatch_state" in frame]
                if blocked == "interleaved_queue":
                    observations = [frame for frame in frames if frame.get("type") == "queued"]
                    queued_notice = next(frame for frame in observations if frame["request_id"] == queued.request_id)
                    assert queued_notice["dispatch_state"] == second_clear
                    assert queued_notice["content"] == queued_frame["content"]
                    assert queued_frame["dispatch_state"] not in snapshots
                    assert second_clear in snapshots[:-1]
                elif blocked != "rest_reconnect":
                    assert clear in snapshots[:-1]
        finally:
            release.set()
            (work / "finish-activity-fixture").touch()
            if reset is not None:
                assert (await reset).status_code == 200


@pytest.mark.parametrize("phase", ["withdraw_commit", "admit_commit", "after_admit", "archive_withdraw_commit", "condition_after_contention"])
async def test_acp_owner_failure_reconciles_only_committed_queue_changes(acp_installation, monkeypatch, phase):
    from server.db.base import DatabaseBusy
    from server.sessions.owner import SessionOwnerUnavailable

    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    boot, db, work, agent_id = acp_installation
    managers = []
    entered, release = asyncio.Event(), asyncio.Event()
    checking, reconciled = asyncio.Event(), asyncio.Event()
    publishing, published = asyncio.Event(), asyncio.Event()
    withdraw = phase in {"withdraw_commit", "archive_withdraw_commit"}
    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "owner-failure-queue", "fixture child activity deadline after root")
        await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
        owner = manager._session_owners[id(manager.get_session(sid))]
        first = await manager.start_message(sid, "First pending request")
        second = (first if phase == "condition_after_contention" else
                  await manager.start_message(sid, "Second pending request"))
        before = (await _events(socket, lambda frame: frame.get("type") == "queued"
                                and frame.get("request_id") == second.request_id))[-1]["dispatch_state"]
        expected_before = list(dict.fromkeys([first.request_id, second.request_id]))
        assert [item["request_id"] for item in before["items"]] == expected_before

        if phase == "after_admit":
            async def hold_previous_work(*, withdraw_returns):
                entered.set()
                await release.wait()

            monkeypatch.setattr(owner.runtime, "_withdraw_batch_work", hold_previous_work)
        else:
            execute, commit = db.conn.execute, db.conn.commit
            prefix = "UPDATE client_submissions AS i SET execution_state=CASE" if withdraw else (
                "INSERT INTO client_submissions"
            )
            selected = False

            async def observe_sql(sql, *args, **kwargs):
                nonlocal selected
                cursor = await execute(sql, *args, **kwargs)
                if db._write_owner is owner.task and sql.startswith(prefix):
                    selected = True
                return cursor

            async def hold_commit():
                nonlocal selected
                if selected:
                    selected = False
                    entered.set()
                    await release.wait()
                await commit()

            monkeypatch.setattr(db.conn, "execute", observe_sql)
            monkeypatch.setattr(db.conn, "commit", hold_commit)
        if phase == "archive_withdraw_commit":
            read = db.unsettled_submission_ids

            async def hold_reconciliation(*args, **kwargs):
                checking.set()
                await reconciled.wait()
                return await read(*args, **kwargs)

            async def hold_failed_owner_publication(event):
                if event.get("_dispatch_observation") and event["dispatch_state"]["paused"]:
                    publishing.set()
                    await published.wait()

            monkeypatch.setattr(db, "unsettled_submission_ids", hold_reconciliation)
            manager.on_broadcast("hold-failed-owner-observation", hold_failed_owner_publication)
        elif phase == "condition_after_contention":
            read = db.unsettled_submission_ids

            async def read_with_contention(*args, **kwargs):
                if not checking.is_set():
                    checking.set()
                    raise DatabaseBusy("Controlled failure to acquire the queue read")
                await reconciled.wait()
                return await read(*args, **kwargs)

            monkeypatch.setattr(db, "unsettled_submission_ids", read_with_contention)
        submit = (manager.reset_session(sid) if withdraw else
                  manager.start_message(sid, "New pending request", client_request_id="cancelled-admission"))
        command = asyncio.create_task(submit)
        archive = None
        try:
            await asyncio.wait_for(entered.wait(), 4)
            owner.task.cancel()
            await asyncio.sleep(0)
            release.set()
            with pytest.raises(SessionOwnerUnavailable):
                await asyncio.wait_for(command, 4)
            await asyncio.gather(owner.task, return_exceptions=True)
            if phase == "archive_withdraw_commit":
                await asyncio.wait_for(checking.wait(), 4)
                await asyncio.wait_for(publishing.wait(), 4)
                archive = asyncio.create_task(manager.archive_session(sid, replace=False))
                async with asyncio.timeout(4):
                    while owner.session._archive_reservation is None:
                        await asyncio.sleep(.01)
                assert manager.get_session(sid) is owner.session, "Archive read dispatch before queue reconciliation"
                reconciled.set()
                await asyncio.wait_for(archive, 4)
                states = await _events(socket, lambda frame: frame.get("type") == "session_archived")
                archived = states[-1]["dispatch_state"]
                assert archived["paused"]
                assert [item["request_id"] for item in archived["items"]] == [second.request_id]
                assert manager.get_session(sid) is None
                assert not owner.cleanup.done()
                published.set()
                await asyncio.wait_for(asyncio.shield(owner.cleanup), 5)
                assert owner.session._dispatch_revision == archived["revision"]
                return
            if phase == "condition_after_contention":
                await asyncio.wait_for(checking.wait(), 4)
                archive = asyncio.create_task(manager.archive_session(sid, replace=False, only_request_id=first.request_id))
                reconciled.set()
                await asyncio.wait_for(archive, 4)
                assert manager.get_session(sid) is owner.session
            await asyncio.wait_for(asyncio.shield(owner.cleanup), 5)

            expected = [second.request_id]
            first_row = await db.get_submission_for_request(sid, first.request_id)
            second_row = await db.get_submission_for_request(sid, second.request_id)
            assert second_row["execution_state"] == "pending"
            if withdraw:
                assert first_row["execution_state"] == "withdrawn"
            else:
                assert first_row["execution_state"] == "pending"
                new = await db.get_client_submission(sid, "cancelled-admission")
                assert new["execution_state"] == "pending"
                expected = [*expected_before, new["request_id"]]
            snapshot = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
            assert snapshot["paused"] and snapshot["revision"] > before["revision"]
            assert [item["request_id"] for item in snapshot["items"]] == expected
            await _events(socket, lambda frame: frame.get("dispatch_state") == snapshot)
        finally:
            release.set()
            reconciled.set()
            published.set()
            (work / "finish-activity-fixture").touch()
            await asyncio.gather(command, return_exceptions=True)
            if archive is not None:
                await asyncio.gather(archive, return_exceptions=True)


@pytest.mark.parametrize(("progress_at", "limited_budget", "success"), [
    (6, None, True),
    (12, None, False),
    (6, "display", True),
    (6, "identities", False),
])
async def test_acp_activity_keeps_its_time_while_the_owner_is_recording(
    acp_installation, acp_deadline_clock, monkeypatch, progress_at, limited_budget, success,
):
    from server import monitor
    from server.harness import _agy_acp_children

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    if limited_budget == "display":
        monkeypatch.setattr(_agy_acp_children, "_DETAIL_COUNT", 0)
    boot, _, work, agent_id = acp_installation
    managers = []
    recording, resume_recording = asyncio.Event(), asyncio.Event()
    parsed_progress, parsed_end = asyncio.Event(), asyncio.Event()
    original_update = AntigravityDriver._receive_update

    def observe_update(driver, io, params, **options):
        output = original_update(driver, io, params, **options)
        update = params["update"]
        if update.get("sessionUpdate") == "tool_call" and update.get("toolCallId") == "investigate":
            parsed_progress.set()
        if update.get("sessionId") == "deadline-child" and update.get("state", {}).get("state") == "idle":
            parsed_end.set()
        return output

    monkeypatch.setattr(AntigravityDriver, "_receive_update", observe_update)
    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        record = manager._handle_stream_event

        async def record_with_gate(session, attempt, event):
            if event.subagent is not None and event.subagent.task_id == "deadline-child" and not recording.is_set():
                if limited_budget == "identities":
                    monkeypatch.setattr(attempt.backend._driver._child_tools, "_max_count", 0)
                recording.set()
                await resume_recording.wait()
            return await record(session, attempt, event)

        monkeypatch.setattr(manager, "_handle_stream_event", record_with_gate)
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "child-while-recording", "fixture child activity deadline after root")
        try:
            await asyncio.wait_for(recording.wait(), 3)
            acp_deadline_clock.offset = progress_at
            (work / "release-child-progress").touch()
            await asyncio.wait_for(parsed_progress.wait(), 3)
            acp_deadline_clock.offset = 12
            (work / "finish-activity-fixture").touch()
            await asyncio.wait_for(parsed_end.wait(), 3)
        finally:
            resume_recording.set()
        frames = await _events(socket, lambda frame: frame["type"] == "result" and frame.get("terminal"))
        outcome = frames[-1]["content"]
        if success:
            assert outcome["status"] == "success"
        else:
            assert outcome["status"] == "failed" and outcome["code"] == "turn_timeout"
        await manager.await_session_execution(sid)
        sample, = [event for event in metrics if event.kind == "antigravity_attempt" and event.session_id == sid]
        assert sample.detail["activity_coverage_limited"] is (limited_budget == "identities")
        assert sample.detail["observations_intact"]


@pytest.mark.parametrize("ending", ["resume", "overall", "disconnect"])
async def test_acp_human_questions_pause_only_the_attempt_clock(
    acp_installation, acp_deadline_clock, monkeypatch, ending,
):
    from server import monitor

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    harness = get_harness(BACKEND)
    monkeypatch.setattr(harness, "profile", replace(harness.profile, idle_timeout_seconds=10, idle_warning_seconds=3))
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", None)
    monkeypatch.setattr(settings, "turn_max_seconds", 30 if ending == "overall" else 0)
    monkeypatch.setattr(settings, "ask_user_question_timeout_seconds", 0)
    boot, _, work, agent_id = acp_installation
    managers = []

    def warning(frame):
        return (frame.get("dispatch_state") or {}).get("idle_warning")

    async with boot(managers.append) as (client, address), connect(address) as socket:
        manager = managers[0]
        sid = await _conversation(client, work, agent_id)
        await _send(socket, sid, "waiting-questions", "fixture child activity deadline after root")
        try:
            await _events(socket, lambda frame: frame.get("task_id") == "deadline-child")
            owner = manager._session_owners[id(manager.get_session(sid))]
            acp_deadline_clock.offset = 4
            owner.wake()
            shown = (await _events(socket, warning))[-1]
            persist = owner.questions._persist
            writing, release = asyncio.Event(), asyncio.Event()

            async def hold_first_write(*args, **kwargs):
                writing.set()
                await release.wait()
                return await persist(*args, **kwargs)

            monkeypatch.setattr(owner.questions, "_persist", hold_first_write)
            question = asyncio.create_task(manager.create_pending_question(sid, [{"question": "First check?"}]))
            try:
                await asyncio.wait_for(writing.wait(), 3)
                snapshot = (await client.get(f"/api/sessions/{sid}")).json()["dispatch_state"]
                assert snapshot.get("idle_warning") is None
                assert snapshot["revision"] > shown["dispatch_state"]["revision"]
                async with asyncio.timeout(1):
                    await _events(socket, lambda frame: frame.get("dispatch_state") == snapshot)
            finally:
                release.set()
                q1 = await question
            q2 = await manager.create_pending_question(sid, [{"question": "Second check?"}])
            assert q1 is not None and q2 is not None
            assert await manager.answer_question(sid, q1, [{"text": "First answer"}])
            monkeypatch.setattr(settings, "turn_max_seconds", 0)
            acp_deadline_clock.offset = 40
            if ending == "overall":
                owner.wake()
            elif ending == "disconnect":
                (work / "disconnect-activity-fixture").touch()
            else:
                owner.wake()
                snapshot = (await client.get(f"/api/sessions/{sid}")).json()
                assert [question["question_id"] for question in snapshot["pending_questions"]] == [q2]
                assert snapshot["dispatch_state"].get("idle_warning") is None
                assert await manager.answer_question(sid, q2, [{"text": "Second answer"}])
                acp_deadline_clock.offset = 44
                owner.wake()
                assert warning((await _events(socket, warning))[-1])["after_seconds"] == 3
                (work / "finish-activity-fixture").touch()
            terminal = (await _events(socket, lambda event: event["type"] == "result" and event.get("terminal")))[-1]
        finally:
            if ending != "disconnect":
                (work / "finish-activity-fixture").touch()
        outcome = terminal["content"]
        if ending == "overall":
            assert outcome["code"] == "turn_timeout"
            assert "30s maximum duration" in outcome["message"]
        elif ending == "disconnect":
            assert outcome["status"] == "failed" and outcome["provider_code"] == "native_collection_incomplete", outcome
            assert outcome["code"] is None
        else:
            assert outcome["status"] == "success"
        await manager.await_session_execution(sid)
        metric, = [event for event in metrics if event.kind == "antigravity_attempt" and event.session_id == sid]
        assert metric.detail["idle_suspended"] is (ending != "resume")
        snapshot = (await client.get(f"/api/sessions/{sid}")).json()
        assert snapshot["pending_questions"] == [] and snapshot["dispatch_state"].get("idle_warning") is None


async def test_acp_unattended_question_cannot_extend_a_scheduled_attempt(
    acp_installation, acp_deadline_clock, monkeypatch,
):
    from server import monitor
    from server.scheduler import ScheduleRunner
    from tests.schedule_support import dispatch_schedule, save_schedule

    metrics = []
    monkeypatch.setattr(monitor, "record", metrics.append)
    monkeypatch.setattr(antigravity_acp, "_conversation_client_capabilities", lambda: {"subagents": {}})
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    boot, db, _, agent_id = acp_installation
    managers = []
    async with boot(managers.append) as (_, address), connect(address) as socket:
        manager = managers[0]
        runner = ScheduleRunner(manager, db)
        schedule_id = "acp-unattended-idle"
        await save_schedule(db, schedule_id=schedule_id, agent_id=agent_id, name="Watch child",
                            prompt="fixture child activity deadline after root", interval_seconds=60,
                            created_at="2026-01-01T00:00:00+00:00")
        await runner.initialize(paused=True)
        firing = asyncio.create_task(dispatch_schedule(runner, schedule_id))
        try:
            started = (await _events(socket, lambda frame: frame.get("task_id") == "deadline-child"))[-1]
            sid, request_id = started["session_id"], started["request_id"]
            assert (await db.get_schedule_definition(schedule_id))["last_completed_at"] is None
            acp_deadline_clock.offset = 6
            await manager.create_pending_question(sid, [{"question": "Who can decide?"}])
            closed = (await _events(socket, lambda frame: frame["type"] == "question_closed"))[-1]
            assert closed["reason"] == "needs_input"
            acp_deadline_clock.offset = 12
            manager._session_owners[id(manager.get_session(sid))].wake()
            await asyncio.wait_for(firing, 4)
            row = await db.get_schedule_definition(schedule_id)
            assert row["last_run_session_id"] == sid and row["last_completed_at"] is not None
            saved = await db.read_session_result(sid, request_id)
            assert saved.outcome.code == "turn_timeout"
            assert "10s without validated activity" in saved.outcome.message
            metric, = [event for event in metrics if event.kind == "antigravity_attempt" and event.session_id == sid]
            assert metric.error_code == saved.outcome.code
            assert metric.detail["request_source"] == "schedule" and metric.detail["end_reason"] == "idle"
        finally:
            if not firing.done():
                firing.cancel()
                await asyncio.gather(firing, return_exceptions=True)
            await runner.shutdown()
