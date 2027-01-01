"""Applications talking to agents (docs/implemented/app-agent-access.md).

Covers the manager (conversations as sessions, the prompt the agent reads,
every cap and every refusal) and the HTTP surface an app actually calls,
including the scoped token a backend script is given — which must open exactly
one application and nothing else.

No harness ever spawns: `start_message` is replaced with a fake that plays the
broadcast events a real turn would emit, which is also what makes the event
vocabulary assertable.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import os
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient

from server import app_agent as app_agent_mod
from server.agent_manager import AgentManager
from server.app_agent import (
    ORIGIN_APP,
    AppAgentError,
    AppAgentManager,
)
from server.app_backends import script_env
from server.applications import (
    ApplicationError,
    ApplicationManager,
    app_scope_token,
    data_dir_for,
    is_app_scope_token,
)
from server.applications import (
    application_manager as singleton_application_manager,
)
from server.config import settings
from server.database import Database
from server.db.base import DatabaseBusy
from server.main import app
from server.models import MessageContent
from server.routers import agents as agents_mod
from server.routers import applications as applications_mod
from server.runtime_record_reads import RuntimeRecordError
from server.runtime_records import ClaudeAnswerSource
from server.session_manager import SessionManager, session_manager
from server.sessions.client_submissions import input_digest
from server.sessions.observation import RequestObservation
from server.sessions.runtime_types import (
    QuotaExceeded,
    SessionAdmissionBusy,
    SessionMailboxFull,
)
from server.users import UserManager
from tests.accounts import create_account
from tests.app_sse import app_sse_event
from tests.fake_run import capture_model_runs
from tests.session_runtime import wait_dispatch_idle
from tests.submission import accepted_receipt

# --------------------------------------------------------------- fixtures


@pytest.fixture
def apps_root(tmp_path, monkeypatch):
    root = tmp_path / "applications"
    monkeypatch.setattr(settings, "applications_dir", str(root))
    return root


@contextlib.asynccontextmanager
async def _app_database():
    d = Database(":memory:")
    try:
        await d.initialize()
        yield d
    finally:
        await d.close()


@pytest.fixture
async def storage():
    async with _app_database() as database:
        yield database


@pytest.fixture
async def db(tmp_path):
    async with _app_database() as database:
        await create_account(database, extra_roots=[tmp_path])
        yield database


@pytest.fixture
async def mgr(db):
    m = SessionManager()
    await m.initialize(db)
    yield m


@pytest.fixture
async def am(mgr, db, apps_root):
    m = ApplicationManager()
    m.bind(session_mgr=mgr, db=db)
    yield m
    m.shutdown()


@pytest.fixture
async def aam(mgr, db, am):
    m = AppAgentManager()
    m.bind(session_mgr=mgr, db=db, app_mgr=am)
    yield m
    m.shutdown()


def _finished_receipt(request_id):
    receipt = accepted_receipt(request_id)
    driver = asyncio.get_running_loop().create_future()
    driver.set_result(None)
    return replace(receipt, execution=RequestObservation(receipt.request_id, None, driver))


class FakeTurns:
    """Stands in for the harness: records prompts and plays back the events a
    turn would broadcast. `script` is what the agent "says"."""

    def __init__(self, mgr):
        self.mgr = mgr
        self.prompts: list[tuple[str, str]] = []
        self.reply = "Sure — the article argues three things."
        self.is_error = False
        self.emit = True
        self.receipts = {}

    async def complete(self, turn):
        self.receipts[turn.request_id]._completion.set_result(accepted_receipt(turn.request_id).completion)
        await turn.observer

    async def start_message(self, session_id, prompt, attachment_ids=None, **kw):
        self.prompts.append((session_id, prompt))
        receipt = _finished_receipt(kw.get("request_id"))
        if not self.emit:
            receipt = replace(receipt, _completion=asyncio.get_running_loop().create_future())
        self.receipts[receipt.request_id] = receipt
        if not self.emit:
            return receipt
        async def broadcast(event):
            await self.mgr._broadcast({**event, "request_id": receipt.request_id})
        for chunk in ("Sure — ", "the article "):
            await broadcast(
                {"type": "assistant_delta", "session_id": session_id, "content": chunk}
            )
        await broadcast(
            {"type": "tool_use", "session_id": session_id, "tool": "WebFetch",
             "input": {"url": "http://x"}, "tool_use_id": "t1"}
        )
        if not self.is_error:
            await broadcast(
                {"type": "assistant_text", "session_id": session_id,
                 "content": self.reply}
            )
        await broadcast(
            {"type": "result", "session_id": session_id, "is_error": self.is_error,
             "cost": 0.004}
        )
        return receipt


@pytest.fixture
def turns(mgr, monkeypatch):
    fake = FakeTurns(mgr)
    monkeypatch.setattr(mgr, "start_message", fake.start_message)
    return fake


async def _make_app(am, db, *, name="SmartReader") -> dict:
    owner = (await db.get_system_agent())["user_id"]
    agent = await AgentManager(db).create_agent(name=f"{name} Agent", user_id=owner)
    return await am.create_application(
        name=name,
        description="Reads a page and talks about it",
        agent_id=agent["id"],
    )


# ------------------------------------------------------------ the token


@pytest.mark.asyncio
async def test_closed_admission_refuses_app_turn_without_leaving_a_waiter(aam, am, db, mgr):
    mgr._admission_closed = True
    row = await _make_app(am, db)
    with pytest.raises(AppAgentError) as exc:
        await aam.begin_turn(row, message="Summarize this article")
    assert exc.value.status_code == 409
    assert "closed" in exc.value.message.lower()
    assert not aam._turns


@pytest.mark.parametrize("reason", [DatabaseBusy, QuotaExceeded, SessionAdmissionBusy, SessionMailboxFull])
async def test_repeated_refusal_reclaims_only_new_empty_conversations(
    aam, am, db, mgr, turns, monkeypatch, reason,
):
    row = await _make_app(am, db)
    existing = (await aam.ask(row, message="first"))["conversation_id"]
    monkeypatch.setattr(app_agent_mod, "MAX_CONVERSATIONS_PER_APP", 2)

    async def refuse(*args, **kwargs):
        raise reason("controlled refusal")

    with monkeypatch.context() as patch:
        if reason is DatabaseBusy:
            # A busy BEGIN must reach the caller without killing the Owner
            # needed to serialize conditional deletion.
            patch.setattr(mgr, "start_message", SessionManager.start_message.__get__(mgr))
            patch.setattr(db, "admit_client_submission", refuse)
        else:
            patch.setattr(mgr, "start_message", refuse)
        for target in (existing, None, None):
            with pytest.raises(AppAgentError, match="controlled refusal|storage") as error:
                await aam.begin_turn(row, conversation_id=target, message="refused")
            assert error.value.status_code == (429 if reason is QuotaExceeded else 409)
            assert [item["id"] for item in aam.list_conversations(row["id"])] == [existing]
            assert list(await db.application_conversation_ids(row["id"])) == [existing]
            assert not aam.drain_blockers()
    assert (await aam.ask(row, message="accepted"))["conversation_id"] != existing


@pytest.mark.parametrize("competing_input", [False, True])
async def test_first_refusal_retains_cleanup_across_busy_proof_and_delete(
    aam, am, db, mgr, monkeypatch, competing_input,
):
    runs = capture_model_runs(mgr, monkeypatch)
    row = await _make_app(am, db)
    await mgr.await_session_execution(row["session_id"], timeout=3)
    admit, proof, delete = db.admit_client_submission, db.session_has_inputs, db.delete_session_and_unbind_applications
    refused = []
    busy = asyncio.Event()
    input_admitted = asyncio.Event()
    attempts = []

    async def refuse_first(session_id, *args, **kwargs):
        if not refused:
            refused.append(session_id)
            raise DatabaseBusy("first admission busy")
        return await admit(session_id, *args, **kwargs)

    async def busy_proof(session_id):
        if refused == [session_id] and not busy.is_set():
            busy.set()
            raise DatabaseBusy("still busy during empty check")
        return await proof(session_id)

    async def busy_delete(session_id, **kwargs):
        attempts.append(session_id)
        if len(attempts) == 1:
            raise DatabaseBusy("still busy during delete")
        return await delete(session_id, **kwargs)

    monkeypatch.setattr(db, "admit_client_submission", refuse_first)
    monkeypatch.setattr(db, "session_has_inputs", busy_proof)
    monkeypatch.setattr(db, "delete_session_and_unbind_applications", busy_delete)
    if competing_input:
        delete_session = mgr.delete_session

        async def ordered_delete(session_id, **kwargs):
            # Hold the retry outside the Owner so Submit can run even when
            # file preparation outlasts the cleanup backoff.
            if refused == [session_id] and busy.is_set():
                await asyncio.wait_for(input_admitted.wait(), 3)
            return await delete_session(session_id, **kwargs)

        monkeypatch.setattr(mgr, "delete_session", ordered_delete)
    turn = asyncio.create_task(aam.begin_turn(row, message="first"))
    try:
        await asyncio.wait_for(busy.wait(), 3)
        if competing_input:
            other = await mgr.start_message(refused[0], "Keep this human input")
            assert other.disposition == "accepted"
            input_admitted.set()
            await asyncio.wait_for(other.wait(), 3)
        with pytest.raises(AppAgentError) as error:
            await asyncio.wait_for(turn, 3)
        assert error.value.status_code == 409
        expected = refused if competing_input else []
        assert list(await db.application_conversation_ids(row["id"])) == expected
        assert [item["id"] for item in aam.list_conversations(row["id"])] == expected
        assert attempts == ([] if competing_input else refused * 2)
        assert [run.session_id for run in runs if run.session_id in refused] == expected
        assert not aam.drain_blockers()
    finally:
        input_admitted.set()
        await asyncio.gather(turn, return_exceptions=True)


def test_scope_token_is_per_app_and_not_the_master_token():
    a, b = app_scope_token("app-a"), app_scope_token("app-b")
    assert a != b
    assert a != settings.auth_token
    assert is_app_scope_token("app-a", a)
    # The whole point: A's token proves nothing about B.
    assert not is_app_scope_token("app-b", a)
    assert not is_app_scope_token("app-a", "")
    assert not is_app_scope_token("app-a", None)


def test_scope_token_follows_the_master_key(monkeypatch):
    """Rotating the server's master key rotates every application's token with
    it, which is the whole reason this is derived rather than stored.

    It used to follow `OCTOPUS_AUTH_TOKEN`. With accounts that is the wrong
    lifetime (multi-tenancy.md §7): a token belonging to a *person* would have
    locked every running application backend out the moment somebody changed
    their password.
    """
    from server import crypto

    monkeypatch.setattr(settings, "master_key", "master-key-one")
    crypto._MASTER_CACHE.clear()
    before = app_scope_token("app-a")

    monkeypatch.setattr(settings, "master_key", "master-key-two")
    crypto._MASTER_CACHE.clear()
    assert app_scope_token("app-a") != before

    # And a person's credential no longer moves it.
    monkeypatch.setattr(settings, "auth_token", "some-other-token")
    assert app_scope_token("app-a") != before
    monkeypatch.setattr(settings, "master_key", "master-key-one")
    crypto._MASTER_CACHE.clear()
    assert app_scope_token("app-a") == before


def test_backend_scripts_get_the_agent_api_but_never_the_master_token():
    env = script_env("app-a", "/tmp/app-a")
    assert env["OCTOPUS_AGENT_API"].endswith("/apps/app-a/agent")
    assert env["OCTOPUS_APP_TOKEN"] == app_scope_token("app-a")
    assert settings.auth_token not in env.values()


# ------------------------------------------------------- the conversation


@pytest.mark.asyncio
async def test_ask_opens_a_conversation_and_returns_the_reply(aam, am, db, turns):
    row = await _make_app(am, db)
    turns.prompts.clear()

    out = await aam.ask(row, message="What does it say?")

    assert out["reply"] == turns.reply
    assert out["cost"] == 0.004
    session = aam.session_mgr.get_session(out["conversation_id"])
    assert session.origin == ORIGIN_APP
    assert session.app_id == row["id"]
    # Files the agent writes belong to the app's state, not its source.
    assert session.working_dir == data_dir_for(row["app_dir"])
    assert os.path.isdir(session.working_dir)


async def test_app_rejects_multiline_wiki_command_before_registration(aam, am, db, turns):
    row = await _make_app(am, db)
    turns.prompts.clear()
    with pytest.raises(AppAgentError, match="first line") as refused:
        await aam.ask(row, message="\n/wiki\nmaintain Library/A.md")
    assert refused.value.status_code == 422
    assert not turns.prompts
    await aam.ask(row, message="Question", context="/wiki\nmaintain Library/A.md")
    assert len(turns.prompts) == 1


async def test_app_confirms_literal_path_in_owning_account(aam, am, db, turns, tmp_path):
    from server.wiki.registry import registry

    row = await _make_app(am, db)
    vault = tmp_path / "vault"
    (vault / "Library").mkdir(parents=True)
    (vault / 'Library/A "B.md').write_text("# Selected\n")
    registry.configure(row["user_id"], vault, row["agent_id"])
    turns.prompts.clear()
    await aam.ask(row, message='/wiki maintain Library/A "B.md\nCheck title')
    assert len(turns.prompts) == 1


async def test_app_directory_and_new_requests_isolate_a_bad_bound_agent(aam, am, db, turns):
    row = await _make_app(am, db)
    bound = await db.get_agent(row["agent_id"])
    system = await db.get_system_agent(row["user_id"])
    foreign = await UserManager(db).create_user(username="app-foreign", password="test-password")
    await AgentManager(db).create_agent(name="Invisible", user_id=foreign["id"])
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE agents SET subagents = 'null' WHERE id = ?", (bound["id"],))

    assert {entry["name"] for entry in await aam.list_agents(row["user_id"])} == {bound["name"], system["name"]}
    with pytest.raises(AppAgentError) as error:
        await aam.ask(row, message="Choose the bound agent")
    assert error.value.status_code == 409
    assert bound["id"] in str(error.value) and "subagents" in str(error.value)
    result = await aam.ask(row, agent=system["name"].upper(), message="Choose the healthy neighbor")
    assert aam.session_mgr.get_session(result["conversation_id"]).agent_id == system["id"]
    await db.archive_agent(bound["id"])
    fallback = await aam.ask(row, message="The binding is archived")
    assert aam.session_mgr.get_session(fallback["conversation_id"]).agent_id == system["id"]


async def test_app_continuation_with_bad_agent_keeps_its_original_receipt(aam, am, db, mgr, monkeypatch):
    row = await _make_app(am, db)
    runs = capture_model_runs(mgr, monkeypatch, answer_source=ClaudeAnswerSource(
        kind="claude", session_id="scripted-session", message_id="scripted-answer",
    ))
    first = await aam.begin_turn(row, message="Original ask")
    await wait_dispatch_idle(mgr, first.session_id)
    await asyncio.wait_for(first.done.wait(), 3)
    original = await aam.get_request_status(row["id"], first.session_id, first.request_id)
    assert original["state"] == "completed"
    assert [run.request_id for run in runs if run.session_id == first.session_id] == [first.request_id]

    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE agents SET subagents = '[' WHERE id = ?", (row["agent_id"],))
    with pytest.raises(AppAgentError, match="subagents") as error:
        await aam.begin_turn(row, conversation_id=first.session_id, message="Refuse this ask")
    assert error.value.status_code == 409 and row["agent_id"] in str(error.value)
    assert (await aam.get_request_status(row["id"], first.session_id, first.request_id)) == original
    assert [run.request_id for run in runs if run.session_id == first.session_id] == [first.request_id]

    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE agents SET subagents = '[]' WHERE id = ?", (row["agent_id"],))
    retry = await aam.begin_turn(row, conversation_id=first.session_id, message="Run after repair")
    await wait_dispatch_idle(mgr, retry.session_id)
    assert retry.session_id == first.session_id
    assert [run.request_id for run in runs if run.session_id == first.session_id] == [first.request_id, retry.request_id]


@pytest.mark.asyncio
async def test_the_first_turn_carries_the_preamble_and_later_ones_do_not(
    aam, am, db, turns
):
    row = await _make_app(am, db)
    turns.prompts.clear()

    first = await aam.ask(row, message="What does it say?", context="ARTICLE BODY")
    _, prompt = turns.prompts[-1]
    assert 'inside "SmartReader"' in prompt
    assert "Do NOT edit this application's code" in prompt
    assert "[app:SmartReader]" in prompt
    # Context is labelled as material, not as the person talking.
    assert "--- context from the application ---\nARTICLE BODY" in prompt

    await aam.ask(
        row, message="And the second point?", conversation_id=first["conversation_id"]
    )
    sid, second = turns.prompts[-1]
    assert sid == first["conversation_id"]
    assert "inside \"SmartReader\"" not in second
    assert "[app:SmartReader]\nAnd the second point?" in second
    # One session, two turns — that's what makes it a conversation.
    assert len(aam.list_conversations(row["id"])) == 1


@pytest.mark.asyncio
async def test_agent_is_addressed_by_name_and_defaults_to_the_apps_own(
    aam, am, db, turns
):
    row = await _make_app(am, db)
    other = await AgentManager(db).create_agent(name="Vera", user_id=(await db.get_system_agent())["user_id"])

    out = await aam.ask(row, message="hi")
    assert aam.session_mgr.get_session(out["conversation_id"]).agent_id == row["agent_id"]

    named = await aam.ask(row, message="hi", agent="vera")
    assert aam.session_mgr.get_session(named["conversation_id"]).agent_id == other["id"]

    with pytest.raises(AppAgentError) as e:
        await aam.ask(row, message="hi", agent="nobody")
    assert e.value.status_code == 404


@pytest.mark.asyncio
async def test_listing_agents_says_who_can_be_addressed(aam, am, db, turns):
    row = await _make_app(am, db)
    await AgentManager(db).create_agent(name="Vera", description="researcher", user_id=row["user_id"])
    listed = await aam.list_agents(row["user_id"])
    assert "Vera" in [a["name"] for a in listed]
    # Nothing about how an agent is wired up leaks to an app.
    assert set(listed[0]) == {"name", "description", "avatar", "is_default"}


@pytest.mark.asyncio
async def test_a_conversation_belongs_to_exactly_one_app(aam, am, db, turns):
    a = await _make_app(am, db, name="SmartReader")
    b = await _make_app(am, db, name="Other App")
    out = await aam.ask(a, message="hi")

    with pytest.raises(AppAgentError) as e:
        await aam.ask(b, message="hi", conversation_id=out["conversation_id"])
    # 404, not 403: a different answer would confirm the thread exists.
    assert e.value.status_code == 404
    assert aam.list_conversations(b["id"]) == []


@pytest.mark.asyncio
async def test_transcript_comes_back_for_a_reload(aam, am, db, turns, mgr):
    row = await _make_app(am, db)
    out = await aam.ask(row, message="What does it say?")
    # The fake harness never persists, so write what a real turn would.
    session = mgr.get_session(out["conversation_id"])
    await mgr._persist_message(
        session,
        MessageContent(role="assistant", type="text", content=turns.reply),
    )
    detail = await aam.get_conversation(row["id"], out["conversation_id"])
    assert detail["id"] == out["conversation_id"]
    assert [m["text"] for m in detail["messages"]] == [turns.reply]


async def test_history_request_association_scans_stay_constant_and_preserve_committed_selection(aam, am, db, mgr, turns, tmp_path, monkeypatch):
    app_row = await _make_app(am, db)
    scan_counts = []
    group_seqs = {}
    original_load = db.load_messages
    original_result = app_agent_mod.committed_result

    class CountedRows(list):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    async def counted_load(session_id, **options):
        rows = CountedRows(await original_load(session_id, **options))
        scan_counts.append(rows)
        return rows

    def counted_result(input_request_id, request_id, rows, **options):
        group_seqs[request_id] = [row["seq"] for row in rows]
        return original_result(input_request_id, request_id, rows, **options)

    monkeypatch.setattr(db, "load_messages", counted_load)
    monkeypatch.setattr(app_agent_mod, "committed_result", counted_result)
    for count in (1, 16):
        group_seqs.clear()
        session = await mgr.create_session(app_row["agent_id"], "History", str(tmp_path), origin=ORIGIN_APP, app_id=app_row["id"])
        expected = []
        for index in range(count):
            request = f"request-{index}"
            associated_request = request if index % 3 == 0 else f"request-{index - 1}" if index % 3 == 1 else "legacy-only"
            for offset, attempt in enumerate(("old", "final")):
                await db.append_message(session_id=session.id, seq=index * 3 + offset, role="assistant", type="text",
                    content=f"{attempt} answer {index}", runtime_metadata={"request_id": request, "attempt_id": attempt, "native": {
                        "thread_id": "root", "root_thread_id": "root", "turn_id": request, "root_turn_id": request,
                        "item_id": f"item-{offset}", "phase": "final_answer"}},
                    tool_input={"attempt_context": {"request_id": associated_request, "attempt_id": attempt}})
            empty = index % 3 == 0
            await db.record_terminal(session_id=session.id, seq=index * 3 + 2, role="system", type="result", request_id=request,
                content={"kind": "outcome", "request_id": request, "status": "success", "final_answer": {
                    "thread_id": "root", "turn_id": request, "message_seqs": [] if empty else [index * 3 + 1]}},
                tool_input={"attempt_context": {"request_id": request, "attempt_id": "final"}}, created_at="time")
            if not empty:
                expected.append({"role": "assistant", "text": f"final answer {index}", "seq": index * 3 + 1})
        # This association is not native; broadening the validation set would
        # reject it. It also exercises different association IDs on one row.
        await db.append_message(session_id=session.id, seq=count * 3, role="system", type="result", content="not a native outcome",
                                tool_input={"attempt_context": {"request_id": "legacy-only"}})
        detail = await aam.get_conversation(app_row["id"], session.id)
        assert detail["messages"] == expected
        assert set(group_seqs) == {f"request-{index}" for index in range(count)}
        assert all(len(seqs) == len(set(seqs)) and seqs == sorted(seqs) for seqs in group_seqs.values())
        if count == 16:
            assert group_seqs["request-0"] == [0, 1, 2, 3, 4]
            assert group_seqs["request-1"] == [3, 4, 5]
    assert scan_counts[0].scans == scan_counts[1].scans


@pytest.mark.parametrize("attempt_context", [None, "tool-supplied value", ["tool-supplied value"]])
async def test_conversation_history_accepts_opaque_tool_attempt_context(aam, am, db, mgr, turns, tmp_path, attempt_context):
    app_row = await _make_app(am, db)
    session = await mgr.create_session(app_row["agent_id"], "Tool history", str(tmp_path), origin=ORIGIN_APP, app_id=app_row["id"])
    await db.append_message(session_id=session.id, seq=0, role="assistant", type="text", content="Recorded answer",
        runtime_metadata={"request_id": "native", "attempt_id": "final", "native": {
            "thread_id": "root", "root_thread_id": "root", "turn_id": "turn", "root_turn_id": "turn", "item_id": "answer", "phase": "final_answer"}})
    await db.append_message(session_id=session.id, seq=1, role="assistant", type="tool_use", content="Tool call",
        runtime_metadata={"request_id": "native", "attempt_id": "final"}, tool_input={"attempt_context": attempt_context})
    await db.record_terminal(session_id=session.id, seq=2, role="system", type="result", request_id="native", created_at="time",
        content={"kind": "outcome", "request_id": "native", "status": "success", "final_answer": {
            "thread_id": "root", "turn_id": "turn", "message_seqs": [0]}},
        tool_input={"attempt_context": {"request_id": "native", "attempt_id": "final"}})
    detail = await aam.get_conversation(app_row["id"], session.id)
    assert detail["messages"] == [{"role": "assistant", "text": "Recorded answer", "seq": 0}]


@pytest.mark.parametrize("invalid", ["missing", "duplicate", "other_attempt"])
async def test_conversation_history_rejects_invalid_committed_native_answers(aam, am, db, mgr, turns, tmp_path, invalid):
    app_row = await _make_app(am, db)
    session = await mgr.create_session(app_row["agent_id"], "Invalid history", str(tmp_path), origin=ORIGIN_APP, app_id=app_row["id"])
    await db.append_message(session_id=session.id, seq=0, role="assistant", type="text", content="Must not substitute this text",
        runtime_metadata={"request_id": "native", "attempt_id": "other" if invalid == "other_attempt" else "final", "native": {
            "thread_id": "root", "root_thread_id": "root", "turn_id": "turn", "root_turn_id": "turn", "item_id": "answer", "phase": "final_answer"}},
        tool_input={"attempt_context": {"request_id": "native", "attempt_id": "final"}})
    await db.record_terminal(session_id=session.id, seq=1, role="system", type="result", request_id="native", created_at="time",
        content={"kind": "outcome", "request_id": "native", "status": "success", "final_answer": {
            "thread_id": "root", "turn_id": "turn", "message_seqs": {"missing": [999], "duplicate": [0, 0], "other_attempt": [0]}[invalid]}},
        tool_input={"attempt_context": {"request_id": "native", "attempt_id": "final"}})
    with pytest.raises(AppAgentError, match="answer_reference_invalid") as error:
        await aam.get_conversation(app_row["id"], session.id)
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_deleting_a_conversation_and_deleting_the_app(aam, am, db, turns):
    row = await _make_app(am, db)
    first = await aam.ask(row, message="one")
    second = await aam.ask(row, message="two")
    assert len(aam.list_conversations(row["id"])) == 2

    await aam.delete_conversation(row["id"], first["conversation_id"])
    assert [c["id"] for c in aam.list_conversations(row["id"])] == [
        second["conversation_id"]
    ]

    # Deleting the application takes the rest with it — they belong to a
    # program that no longer exists.
    app_agent_mod.app_agent_manager.bind(
        session_mgr=aam.session_mgr, db=db, app_mgr=am
    )
    try:
        await am.delete_application(row["id"])
    finally:
        app_agent_mod.app_agent_manager.shutdown()
    assert aam.session_mgr.get_session(second["conversation_id"]) is None


async def test_app_cleanup_only_deletes_its_own_live_and_archived_conversations(aam, am, db, mgr, turns):
    app_row = await _make_app(am, db)
    other = await _make_app(am, db, name="Other")
    app_id, agent = app_row["id"], app_row["agent_id"]
    live = await mgr.create_session(agent, origin="app", app_id=app_id)
    archived = await mgr.create_session(agent, origin="app", app_id=app_id)
    await mgr.archive_session(archived.id, replace=False)
    build = await mgr.create_session(agent, origin="application", app_id=app_id)
    sibling = await mgr.create_session(other["agent_id"], origin="app", app_id=other["id"])
    owner, _ = await create_account(db, username="other-owner")
    foreign_agent = await db.get_system_agent(owner["id"])
    foreign = await mgr.create_session(foreign_agent["id"], origin="app", app_id=app_id)

    assert await aam.delete_conversations_for_app(app_id) == 2
    assert await aam.delete_conversations_for_app(app_id) == 0
    for removed in (live, archived):
        assert await db.get_session_binding(removed.id) is None
    for retained in (build, sibling, foreign):
        assert await db.get_session_owner(retained.id) == retained.user_id


async def test_app_cleanup_retries_after_a_concurrent_delete_and_a_failure(aam, am, db, mgr, turns, monkeypatch):
    row = await _make_app(am, db)
    first, gone, pending = [
        await mgr.create_session(row["agent_id"], origin="app", app_id=row["id"]) for _ in range(3)
    ]
    monkeypatch.setattr(app_agent_mod, "app_agent_manager", aam)
    delete = mgr.delete_session

    async def interleave(sid):
        if sid == first.id:
            assert await delete(gone.id)
        if sid == pending.id:
            raise OSError("cleanup interrupted")
        return await delete(sid)

    with monkeypatch.context() as blocked:
        blocked.setattr(mgr, "delete_session", interleave)
        with pytest.raises(ApplicationError, match="cleanup interrupted"):
            await am.delete_application(row["id"])
    assert (await am.get_application(row["id"]))["deletion"]["phase"] == "retiring"
    assert await db.application_conversation_ids(row["id"]) == [pending.id]
    await am.delete_application(row["id"])
    assert await db.get_session_binding(pending.id) is None
    with pytest.raises(ApplicationError) as missing:
        await am.delete_application(row["id"])
    assert missing.value.status_code == 404


# ------------------------------------------------------------------ caps


@pytest.mark.asyncio
async def test_message_and_context_are_bounded(aam, am, db, turns):
    row = await _make_app(am, db)
    with pytest.raises(AppAgentError) as e:
        await aam.ask(row, message="x" * (app_agent_mod.MAX_MESSAGE_CHARS + 1))
    assert e.value.status_code == 413
    with pytest.raises(AppAgentError) as e:
        await aam.ask(
            row, message="hi", context="x" * (app_agent_mod.MAX_CONTEXT_CHARS + 1)
        )
    assert e.value.status_code == 413
    with pytest.raises(AppAgentError) as e:
        await aam.ask(row, message="   ")
    assert e.value.status_code == 400


@pytest.mark.asyncio
async def test_conversations_per_app_are_bounded(aam, am, db, turns, monkeypatch):
    row = await _make_app(am, db)
    monkeypatch.setattr(app_agent_mod, "MAX_CONVERSATIONS_PER_APP", 2)
    await aam.ask(row, message="one")
    await aam.ask(row, message="two")
    with pytest.raises(AppAgentError) as e:
        await aam.ask(row, message="three")
    assert e.value.status_code == 429
    assert "reuse a conversation_id" in e.value.message


@pytest.mark.asyncio
async def test_turns_in_flight_are_bounded(aam, am, db, turns, monkeypatch):
    row = await _make_app(am, db)
    turns.emit = False  # nothing finishes, so the turns stay in flight
    monkeypatch.setattr(app_agent_mod, "MAX_ACTIVE_TURNS_PER_APP", 1)
    await aam.begin_turn(row, message="one")
    with pytest.raises(AppAgentError) as e:
        await aam.begin_turn(row, message="two")
    assert e.value.status_code == 429


@pytest.mark.asyncio
async def test_a_conversation_answers_one_thing_at_a_time(aam, am, db, turns):
    row = await _make_app(am, db)
    turns.emit = False
    started = await aam.begin_turn(row, message="one")
    with pytest.raises(AppAgentError) as e:
        await aam.begin_turn(
            row, message="two", conversation_id=started.session_id
        )
    assert e.value.status_code == 409


@pytest.mark.asyncio
async def test_a_turn_still_unwinding_is_waited_out_not_refused(
    aam, am, db, mgr, turns, monkeypatch
):
    """A real turn broadcasts its result and only *then* finishes unwinding, so
    an app that sends the next message the moment a reply lands would otherwise
    be told its own conversation is busy."""
    row = await _make_app(am, db)
    unwinding = asyncio.Event()
    running = {}
    monkeypatch.setattr(mgr, "session_is_executing", lambda session: session.id in running and not running[session.id].done())

    async def start(session_id, prompt, attachment_ids=None, **kw):
        async def tail():
            await unwinding.wait()

        running[session_id] = asyncio.ensure_future(tail())
        await mgr._broadcast(
            {"type": "result", "session_id": session_id, "is_error": False}
        )
        return _finished_receipt(kw["request_id"])

    monkeypatch.setattr(mgr, "start_message", start)
    first = await aam.ask(row, message="one")

    # The previous turn's task is still alive; release it a beat later.
    async def release():
        await asyncio.sleep(0.05)
        unwinding.set()

    asyncio.ensure_future(release())
    second = await aam.ask(
        row, message="two", conversation_id=first["conversation_id"]
    )
    assert second["conversation_id"] == first["conversation_id"]
    unwinding.set()
    await asyncio.gather(*running.values())


@pytest.mark.asyncio
async def test_a_conversation_busy_with_someone_elses_turn_is_refused(
    aam, am, db, mgr, turns, monkeypatch
):
    row = await _make_app(am, db)
    monkeypatch.setattr(app_agent_mod, "IDLE_WAIT_SECONDS", 0.05)
    running = {}
    monkeypatch.setattr(mgr, "session_is_executing", lambda session: session.id in running and not running[session.id].done())

    async def start(session_id, prompt, attachment_ids=None, **kw):
        running[session_id] = asyncio.ensure_future(asyncio.sleep(30))
        await mgr._broadcast(
            {"type": "result", "session_id": session_id, "is_error": False}
        )
        return _finished_receipt(kw["request_id"])

    monkeypatch.setattr(mgr, "start_message", start)
    first = await aam.ask(row, message="one")
    with pytest.raises(AppAgentError) as e:
        await aam.ask(row, message="two", conversation_id=first["conversation_id"])
    assert e.value.status_code == 409

    # Tidy the stand-in turn up rather than leaving a cancelled task for the
    # loop to complain about at collection time.
    task = running[first["conversation_id"]]
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_an_errored_turn_is_reported_not_swallowed(aam, am, db, turns):
    row = await _make_app(am, db)
    turns.is_error = True
    with pytest.raises(AppAgentError) as e:
        await aam.ask(row, message="hi")
    assert e.value.status_code == 502


async def test_app_waits_through_recovery_events(aam, am, db, mgr, turns):
    row = await _make_app(am, db)
    turns.emit = False
    turn = await aam.begin_turn(row, message="hi", observe_stream=True)
    sid = turn.session_id
    for event in (
        {"type": "result", "is_error": True, "retrying": True},
        {"type": "error", "code": "turn_timeout_retry", "retrying": True},
    ):
        await mgr._broadcast({**event, "session_id": sid, "request_id": turn.request_id})
        assert not turn.done.is_set()
        assert turn.error is None
    await mgr._broadcast({"type": "assistant_text", "session_id": sid, "request_id": turn.request_id, "content": "recovered"})
    await mgr._broadcast({"type": "result", "session_id": sid, "request_id": turn.request_id, "is_error": False})
    assert not turn.done.is_set()
    # This transport stub must acknowledge the original completion too; a
    # successful result notification is no longer a separate completion path.
    receipt = turns.receipts[turn.request_id]
    receipt._completion.set_result(accepted_receipt(turn.request_id)._completion.result())
    async with asyncio.timeout(2):
        events = [app_sse_event(frame) async for frame in aam.stream_turn(turn)]
    assert events[-1]["type"] == "done"
    assert events[-1]["reply"] == "recovered"
    assert not any(event["type"] == "error" for event in events)


@pytest.mark.parametrize("message", [None, "This request conflicts with an already recorded outcome."])
async def test_app_reports_recording_failure_without_a_saved_success(aam, am, db, mgr, turns, message):
    row = await _make_app(am, db)
    turns.emit = False
    turn = await aam.begin_turn(row, message="hi", observe_stream=True)
    await mgr._broadcast({"type": "recording_failed", "session_id": turn.session_id,
                          "request_id": turn.request_id, "recording_state": "unconfirmed", "message": message})
    assert turn.done.is_set()
    events = [app_sse_event(frame) async for frame in aam.stream_turn(turn)]
    assert events[-1]["type"] == "error"
    assert events[-1]["code"] == "recording_unconfirmed"
    assert events[-1]["message"] == (
        (message or "The agent finished, but saving its result is unconfirmed.")
        + " Open the conversation to inspect the recorded messages."
    )
    assert not any(event["type"] == "done" for event in events)


@pytest.mark.asyncio
async def test_ask_that_outlives_its_wait_says_where_the_answer_went(
    aam, am, db, turns, monkeypatch
):
    row = await _make_app(am, db)
    turns.emit = False
    monkeypatch.setattr(app_agent_mod, "ASK_TIMEOUT_SECONDS", 0.05)
    with pytest.raises(AppAgentError) as e:
        await aam.ask(row, message="hi")
    assert e.value.status_code == 504
    assert e.value.recovery["conversation_id"] == turns.prompts[-1][0]
    assert e.value.recovery["request_id"]
    # This fake retains a receipt/capacity slot but starts no real Owner.
    assert e.value.recovery["state"] == "unknown"
    assert e.value.recovery["operation_terminal"] is False
    assert e.value.recovery["status_url"].endswith(e.value.recovery["request_id"])
    # The socket stopped waiting, but the admitted execution still owns its cap.
    turn = aam._turns[e.value.recovery["conversation_id"]]
    assert not turn.done.is_set() and turn.observer is not None
    assert not turn.observer.done() and turn.stream is None
    assert aam.list_conversations(row["id"])[0]["running"]


async def test_request_status_recovers_only_the_original_completed_attempt(aam, am, db, turns):
    row = await _make_app(am, db)
    turns.emit = False
    turn = await aam.begin_turn(row, message="request to recover")
    await turns.complete(turn)
    for seq, (attempt, text) in enumerate([("failed", "obsolete"), ("completed", "one"), ("completed", "two")]):
        await db.append_message(session_id=turn.session_id, seq=seq, role="assistant", type="text", content=text,
            tool_input={"attempt_context": {"request_id": turn.request_id, "attempt_id": attempt}})
    await db.record_terminal(request_id=turn.request_id, session_id=turn.session_id, seq=3, role="system", type="result",
        created_at=datetime.now(UTC).isoformat(),
        content={"kind": "outcome", "request_id": turn.request_id, "status": "success"},
        tool_input={"attempt_context": {"request_id": turn.request_id, "attempt_id": "completed"}})
    status = await aam.get_request_status(row["id"], turn.session_id, turn.request_id)
    assert status["state"] == "completed" and status["reply"] == "one\n\ntwo"
    with pytest.raises(AppAgentError):
        await aam.get_request_status("other-app", turn.session_id, turn.request_id)


@pytest.mark.parametrize(("selection", "body_message"), [
    ([1], None), ([], None), ([0], None), (None, None), ([1], "different-message"),
], ids=["final", "empty", "progress", "missing", "wrong-claude-message"])
async def test_versioned_app_answer_agrees_with_saved_selection(aam, am, db, mgr, turns, selection, body_message):
    app = await _make_app(am, db)
    turns.emit = False
    turn = await aam.begin_turn(app, message="Find the answer", observe_stream=True)
    request = turn.request_id
    scope = {"request_id": request, "attempt_id": "active"}
    address = {**scope, "session_id": turn.session_id}
    source = {"kind": "claude", "session_id": "native"}
    if body_message is not None:
        source["message_id"] = "verified-message"
    root = {**scope, "record": {"version": 1, "source": source}}
    inputs = {"attempt_context": scope}
    outcome = {"kind": "outcome", "request_id": request, "status": "success"}
    if selection is not None:
        outcome["final_answer"] = {"version": 1, "attempt_id": "active", "source": source, "message_seqs": selection}
    frames = []
    async with db.transaction(write=True) as tx:
        for seq, purpose, body in [(0, "progress", "Looking up the answer"), (1, "final_answer", "Saved answer")]:
            body_source = {**source, "message_id": body_message} if body_message is not None else source
            metadata = {**root, "record": {**root["record"], "text_purpose": purpose, "source": body_source}}
            await tx.execute("INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
                             "VALUES(?,?,'assistant','text',?,?)", (turn.session_id, seq, json.dumps(body), json.dumps(metadata)))
            frames.append({**address, "type": "assistant_text", "seq": seq, "content": body, "runtime_metadata": metadata})
        await tx.execute("INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata,tool_input,terminal_request_id) "
                         "VALUES(?,2,'system','result',?,?,?,?)", (turn.session_id, json.dumps(outcome), json.dumps(root),
                                                                 json.dumps(inputs), request))
    for frame in frames:
        await mgr._broadcast(frame)
    await mgr._broadcast({**address, "type": "result", "terminal": True, "seq": 2, "content": outcome,
                          "runtime_metadata": root, "tool_input": inputs})
    receipt = turns.receipts[request]
    receipt._completion.set_result(accepted_receipt(request)._completion.result())
    async with asyncio.timeout(2):
        events = [app_sse_event(frame) async for frame in aam.stream_turn(turn)]
    if selection in ([0], None) or body_message is not None:
        code = "answer_reference_missing" if selection is None else "answer_reference_invalid"
        assert events[-1]["type"] == "error" and events[-1]["code"] == code
        with pytest.raises(AppAgentError, match=code):
            await aam.get_request_status(app["id"], turn.session_id, request)
        return
    expected = "Saved answer" if selection else ""
    assert events[-1]["type"] == "done" and events[-1]["reply"] == expected
    assert (await aam.get_request_status(app["id"], turn.session_id, request))["reply"] == expected
    history = await aam.get_conversation(app["id"], turn.session_id)
    assert [m["text"] for m in history["messages"] if m["role"] == "assistant"] == ([expected] if expected else [])


async def _save_damaged_app_answer(db: Database, session_id: str, request: str, damage: str) -> None:
    attempt = {"request_id": request, "attempt_id": "completed"}
    source = {"kind": "claude", "session_id": "native"}
    answer = {"version": 1, "source": source, "attempt_id": "foreign" if damage == "attempt" else "completed",
              "message_seqs": [0] if damage == "body" else []}
    outcome = {"kind": "outcome", "request_id": request, "status": "success", "final_answer": answer}
    metadata = {**attempt, "record": {"version": 1, "source": source}}
    raw_outcome = json.dumps(outcome)
    if damage == "duplicate-ref-key":
        raw_outcome = raw_outcome.replace('"message_seqs": []', '"message_seqs": [0], "message_seqs": []')
    elif damage == "duplicate-final-answer":
        raw_outcome = raw_outcome.replace('"final_answer":', '"final_answer": null, "final_answer":')
    elif damage == "nonfinite-seq":
        raw_outcome = raw_outcome.replace('"message_seqs": []', '"message_seqs": [1e999]')
    elif damage == "oversized-seq":
        raw_outcome = raw_outcome.replace('"message_seqs": []', '"message_seqs": [' + '9' * 4301 + ']')
    elif damage in {"deep-reference", "very-deep-reference", "very-deep-and-duplicate-status", "very-deep-malformed",
                    "utf16-deep-reference", "utf32-deep-reference", "large-deep-reference"}:
        envelope = json.dumps({key: value for key, value in outcome.items() if key != "final_answer"})
        depth = {"deep-reference": 990, "large-deep-reference": 6_000_000}.get(damage, 100_000)
        raw_outcome = '{"final_answer": ' + "[" * depth + '{"status":"failed"}' + "]" * depth + ", " + envelope[1:]
        if damage == "very-deep-malformed":
            raw_outcome = raw_outcome.replace('{"status":"failed"}', '{"status":"failed",}')
    if damage in {"duplicate-outcome-status", "very-deep-and-duplicate-status"}:
        raw_outcome = raw_outcome.replace('"status": "success"', '"status": "failed", "status": "success"')
    encoded = {"utf16-deep-reference": "utf-16", "utf32-deep-reference": "utf-32-be"}.get(damage)
    async with db.transaction(write=True) as tx:
        if damage == "body":
            await tx.execute("INSERT INTO messages(session_id,seq,role,type,content,tool_input,runtime_metadata) "
                             "VALUES(?,0,'assistant','text','\"Saved\"','',?)", (session_id, json.dumps(
                                 {**metadata, "record": {**metadata["record"], "text_purpose": "final_answer"}}),))
        await tx.execute("INSERT INTO messages(session_id,seq,role,type,content,tool_input,runtime_metadata,terminal_request_id) "
                         "VALUES(?,1,'system','result',?,?,?,?)",
                         (session_id, raw_outcome.encode(encoded) if encoded else raw_outcome,
                          json.dumps({"attempt_context": attempt}), json.dumps(metadata), request))


@pytest.mark.parametrize("damage", ["body", "attempt", "duplicate-ref-key", "duplicate-final-answer",
                                    "nonfinite-seq", "oversized-seq", "deep-reference", "very-deep-reference",
                                    "very-deep-and-duplicate-status", "very-deep-malformed", "duplicate-outcome-status",
                                    "utf16-deep-reference", "utf32-deep-reference", "large-deep-reference"])
async def test_saved_result_retains_outcome_when_answer_is_invalid(storage, tmp_path, damage):
    session_id = "app-conversation"
    request = "saved-request"
    await storage.save_session(session_id, "App conversation", str(tmp_path), "time", origin="app", backend="claude-code")
    await _save_damaged_app_answer(storage, session_id, request, damage)

    saved = await storage.read_session_result(session_id, request)
    with pytest.raises(RuntimeRecordError):
        await storage.load_messages(session_id)
    if damage in {"duplicate-outcome-status", "very-deep-and-duplicate-status", "very-deep-malformed"}:
        assert saved.outcome is None
        return
    assert saved.outcome is not None and saved.outcome.status == "success"
    assert saved.missing == "answer_reference_invalid"


@pytest.mark.parametrize(("damage", "confirmed_outcome"), [
    ("body", True),
    ("utf16-deep-reference", True),
    ("very-deep-and-duplicate-status", False),
], ids=["invalid-body", "unreadable-reference", "unconfirmed-outcome"])
async def test_request_status_reports_an_unavailable_saved_reply(aam, am, db, turns, damage, confirmed_outcome):
    row = await _make_app(am, db)
    turns.emit = False
    turn = await aam.begin_turn(row, message="saved request")
    await turns.complete(turn)
    request = turn.request_id
    backend = await db.conn.execute_fetchall("SELECT backend FROM sessions WHERE id=?", (turn.session_id,))
    assert backend[0][0] == "claude-code"
    session_id, prompt = turns.prompts[-1]
    assert session_id == turn.session_id
    submitted = {"content": prompt, "attachment_ids": [], "wiki_mode": None}
    created, _ = await db.admit_client_submission(
        session_id, request, input_digest(submitted), request,
        payload={"operation": {"kind": "message", **submitted}, "source": "app"},
        receipt={"accepted": True, "disposition": "accepted"},
    )
    assert created
    assert await db.claim_client_submission(session_id, request, request, "app-reply-fixture")
    admitted = await db.get_client_submission(turn.session_id, request)
    assert admitted is not None
    assert (admitted["session_id"], admitted["request_id"]) == (turn.session_id, request)
    assert admitted["receipt"]["accepted"] is True
    assert admitted["execution_owner"] == request
    await _save_damaged_app_answer(db, turn.session_id, request, damage)

    if not confirmed_outcome:
        status = await aam.get_request_status(row["id"], turn.session_id, request)
        assert status["state"] == "unknown"
        return
    with pytest.raises(AppAgentError, match="The recorded reply is unavailable: answer_reference_invalid") as exc:
        await aam.get_request_status(row["id"], turn.session_id, request)
    assert exc.value.status_code == 409


@pytest.mark.parametrize("case", ["saved", "legacy-extension", "outcome-extension", "conflicting"])
async def test_request_status_legacy_answer_requires_legacy_body(aam, am, db, turns, case):
    row = await _make_app(am, db)
    turns.emit = False
    turn = await aam.begin_turn(row, message="saved request")
    await turns.complete(turn)
    request = turn.request_id
    attempt = {"request_id": request, "attempt_id": "completed"}
    native = {"thread_id": "root", "root_thread_id": "root", "turn_id": "turn", "root_turn_id": "turn",
              "item_id": "answer", "phase": "final_answer"}
    metadata = {**attempt, "native": native}
    if case == "conflicting":
        metadata["record"] = {"version": 1, "source": {"kind": "codex", **native}, "text_purpose": "progress"}
    outcome = {"kind": "outcome", "request_id": request, "status": "success",
               "final_answer": {"thread_id": "root", "turn_id": "turn", "message_seqs": [0]}}
    if case == "legacy-extension":
        outcome["final_answer"]["extension"] = {"labels": ["saved annotation"]}
    if case == "outcome-extension":
        outcome["extension"] = {"measurement": float("nan")}
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE sessions SET backend='codex' WHERE id=?", (turn.session_id,))
        await tx.execute("INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
                         "VALUES(?,0,'assistant','text',?,?)",
                         (turn.session_id, json.dumps("Saved answer"), json.dumps(metadata)))
    await db.append_message(turn.session_id, 1, "system", "result", outcome,
                            tool_input={"attempt_context": attempt}, terminal_request_id=request)
    if case == "conflicting":
        with pytest.raises(AppAgentError, match="answer_reference_invalid") as exc:
            await aam.get_request_status(row["id"], turn.session_id, request)
        assert exc.value.status_code == 409
    else:
        status = await aam.get_request_status(row["id"], turn.session_id, request)
        assert status["state"] == "completed" and status["reply"] == "Saved answer"


async def test_request_status_can_read_legacy_outcome_when_only_reference_cannot_decode(aam, am, db, turns, monkeypatch):
    row = await _make_app(am, db)
    turns.emit = False
    turn = await aam.begin_turn(row, message="saved request")
    await turns.complete(turn)
    request = turn.request_id
    attempt = {"request_id": request, "attempt_id": "completed"}
    raw = json.dumps({"kind": "outcome", "request_id": request, "status": "success", "final_answer": []})
    async with db.transaction(write=True) as tx:
        await tx.execute("INSERT INTO messages(session_id,seq,role,type,content,tool_input,terminal_request_id) "
                         "VALUES(?,1,'system','result',?,?,?)",
                         (turn.session_id, raw, json.dumps({"attempt_context": attempt}), request))

    loads = json.loads

    def constrained_loads(value, *args, **kwargs):
        if value == raw:
            raise RecursionError("whole terminal is unavailable to the recursive decoder")
        return loads(value, *args, **kwargs)

    monkeypatch.setattr(json, "loads", constrained_loads)
    saved = await db.read_session_result(turn.session_id, request)
    assert saved.outcome is not None and saved.outcome.status == "success"
    assert saved.missing == "answer_reference_invalid"
    with pytest.raises(AppAgentError, match="answer_reference_invalid") as exc:
        await aam.get_request_status(row["id"], turn.session_id, request)
    assert exc.value.status_code == 409


async def test_request_status_waits_for_the_terminal_transaction_acknowledgment(aam, am, db, turns, monkeypatch):
    row = await _make_app(am, db)
    turns.emit = False
    turn = await aam.begin_turn(row, message="request to recover")
    await turns.complete(turn)
    commit = db.conn.commit
    entered, release = asyncio.Event(), asyncio.Event()

    async def delayed_commit():
        entered.set()
        await release.wait()
        await commit()

    monkeypatch.setattr(db.conn, "commit", delayed_commit)
    writer = asyncio.create_task(db.append_message(session_id=turn.session_id, seq=0, role="system", type="result",
        terminal_request_id=turn.request_id,
        content={"kind": "outcome", "request_id": turn.request_id, "status": "success"}))
    reader = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        reader = asyncio.create_task(aam.get_request_status(row["id"], turn.session_id, turn.request_id))
        await asyncio.sleep(0)
        assert not writer.done() and not reader.done()
        release.set()
        await writer
        assert (await reader)["state"] == "completed"
    finally:
        release.set()
        await asyncio.gather(writer, *([reader] if reader else []), return_exceptions=True)


async def test_reading_a_confirmed_request_does_not_commit_another_request(tmp_path):
    database = Database(str(tmp_path / "app-status.db"))
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    manager = SessionManager()
    await manager.initialize(database)
    agent = await database.get_system_agent()
    session = await manager.create_session(agent["id"], "App status", str(tmp_path), origin=ORIGIN_APP, app_id="app")
    observer = AppAgentManager()
    observer.db, observer.session_mgr = database, manager
    try:
        await database.record_terminal(request_id="confirmed", session_id=session.id, seq=0,
            role="system", type="result", created_at=datetime.now(UTC).isoformat(),
            content={"kind": "outcome", "request_id": "confirmed", "status": "success"})
        reader = None
        with pytest.raises(ValueError, match="abort other request"):
            async with database.transaction() as tx:
                await database._append_message(tx, session_id=session.id, seq=1, role="system", type="result",
                    terminal_request_id="uncertain", content={"kind": "outcome", "request_id": "uncertain", "status": "success"})
                reader = asyncio.create_task(observer.get_request_status("app", session.id, "confirmed"))
                await asyncio.sleep(0)
                assert not reader.done()
                with sqlite3.connect(database._db_path) as independent:
                    assert independent.execute("SELECT terminal_request_id FROM messages WHERE session_id=?", (session.id,)).fetchall() == [("confirmed",)]
                raise ValueError("abort other request")
        assert (await reader)["state"] == "completed"
        assert await database.get_committed_terminal(session.id, "uncertain") is None
    finally:
        await database.close()


# ---------------------------------------------------------------- the stream


@pytest.mark.asyncio
async def test_stream_frames_arrive_in_order(aam, am, db, turns):
    row = await _make_app(am, db)
    turn = await aam.begin_turn(row, message="hi", observe_stream=True)
    events = [app_sse_event(frame) async for frame in aam.stream_turn(turn)]
    kinds = [e["type"] for e in events]
    assert kinds[0] == "conversation"
    assert kinds[-1] == "done"
    assert kinds == ["conversation", "progress", "progress", "tool", "message", "done"]
    assert "".join(e["text"] for e in events if e["type"] == "progress") == "Sure — the article "
    # Correlation identifies the attempt without exposing tool arguments.
    assert [e for e in events if e["type"] == "tool"] == [
        {"type": "tool", "name": "WebFetch", "request_id": turn.request_id, "attempt_id": None}
    ]
    assert events[-1]["reply"] == turns.reply


@pytest.mark.asyncio
async def test_a_question_reaches_the_app(aam, am, db, mgr, turns, monkeypatch):
    row = await _make_app(am, db)

    async def ask_then_question(session_id, prompt, attachment_ids=None, **kw):
        await mgr._broadcast(
            {
                "type": "question_request",
                "session_id": session_id,
                "request_id": kw["request_id"],
                "question_id": "q1",
                "questions": [{"question": "Which one?"}],
            }
        )
        await mgr._broadcast(
            {"type": "result", "session_id": session_id, "is_error": False}
        )
        return _finished_receipt(kw["request_id"])

    monkeypatch.setattr(mgr, "start_message", ask_then_question)
    turn = await aam.begin_turn(row, message="hi", observe_stream=True)
    events = [app_sse_event(frame) async for frame in aam.stream_turn(turn)]
    question = next(e for e in events if e["type"] == "question")
    assert question["question_id"] == "q1"
    assert question["questions"][0]["question"] == "Which one?"


# ------------------------------------------------------------------- HTTP


@pytest.fixture
async def client(apps_root, monkeypatch, db):
    """The real ASGI app, wired to a fresh DB and the singleton managers."""
    database = db
    session_manager.sessions.clear()
    session_manager._admission_closed = False
    await session_manager.initialize(database)

    agents_mod.set_manager(AgentManager(database))
    singleton_application_manager.bind(session_mgr=session_manager, db=database)
    applications_mod.set_manager(singleton_application_manager)
    app_agent_mod.app_agent_manager.bind(
        session_mgr=session_manager,
        db=database,
        app_mgr=singleton_application_manager,
    )

    fake = FakeTurns(session_manager)
    monkeypatch.setattr(session_manager, "start_message", fake.start_message)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        c.turns = fake  # type: ignore[attr-defined]
        yield c

    app_agent_mod.app_agent_manager.shutdown()
    singleton_application_manager.shutdown()


@pytest.fixture
async def account_token(db):
    owner = (await db.get_system_agent())["user_id"]
    return await UserManager(db).issue_token(owner)


async def _api_app(client, account_token, name="SmartReader") -> dict:
    agents = (await client.get("/api/agents", headers={"Authorization": "Bearer " + account_token})).json()
    resp = await client.post(
        "/api/applications",
        json={
            "name": name,
            "description": "Reads a page and talks about it",
            "agent_id": agents[0]["id"],
        },
        headers={"Authorization": "Bearer " + account_token},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@pytest.mark.asyncio
async def test_http_requires_a_credential(client, account_token):
    row = await _api_app(client, account_token)
    assert (await client.get(f"/apps/{row['id']}/agent/agents")).status_code == 401
    assert (
        await client.post(
            f"/apps/{row['id']}/agent/ask", json={"message": "hi"}
        )
    ).status_code == 401


async def test_http_first_timeout_returns_app_scoped_original_request_status(client, monkeypatch, account_token):
    a, b = await _api_app(client, account_token, "Timeout app"), await _api_app(client, account_token, "Other timeout app")
    scoped = {"X-Octopus-App-Token": app_scope_token(a["id"])}
    client.turns.emit = False
    monkeypatch.setattr(app_agent_mod, "ASK_TIMEOUT_SECONDS", .01)
    response = await client.post(f"/apps/{a['id']}/agent/ask", headers=scoped, json={"message": "first ask"})
    assert response.status_code == 504
    recovery = response.json()["detail"]
    assert recovery["code"] == "response_wait_timeout" and recovery["request_id"] and recovery["conversation_id"]
    assert recovery["operation_terminal"] is False
    admitted = len(client.turns.prompts)
    status = await client.get(recovery["status_url"], headers=scoped)
    assert status.status_code == 200 and status.json()["request_id"] == recovery["request_id"]
    assert len(client.turns.prompts) == admitted
    assert (await client.get(recovery["status_url"])).status_code == 401
    other_url = recovery["status_url"].replace(f"/apps/{a['id']}/", f"/apps/{b['id']}/")
    assert (await client.get(other_url, headers=scoped)).status_code == 401
    other_token = {"X-Octopus-App-Token": app_scope_token(b["id"])}
    assert (await client.get(other_url, headers=other_token)).status_code == 404


@pytest.mark.asyncio
async def test_http_accepts_the_apps_own_token_and_only_its_own(client, account_token):
    a = await _api_app(client, account_token, "SmartReader")
    b = await _api_app(client, account_token, "Other App")
    scoped = {"X-Octopus-App-Token": app_scope_token(a["id"])}

    assert (
        await client.get(f"/apps/{a['id']}/agent/agents", headers=scoped)
    ).status_code == 200
    # The same token against another application is simply not a credential.
    assert (
        await client.get(f"/apps/{b['id']}/agent/agents", headers=scoped)
    ).status_code == 401
    # It also works as a bearer, which is what most HTTP clients make easy.
    assert (
        await client.get(
            f"/apps/{a['id']}/agent/agents",
            headers={"Authorization": f"Bearer {app_scope_token(a['id'])}"},
        )
    ).status_code == 200


@pytest.mark.parametrize("signature", ["", "a" * 63, "a" * 65, "F" * 64, "g" * 64, "é" * 64, "０" * 64],
                         ids=["empty", "short", "long", "uppercase", "nonhex", "latin1", "fullwidth"])
def test_app_token_refuses_noncanonical_signature_shapes(signature):
    assert not is_app_scope_token("app-a", signature)


def test_app_token_does_not_hide_a_master_key_failure(monkeypatch):
    from server import crypto

    token = app_scope_token("app-a")

    def unavailable():
        raise OSError("master key unavailable")

    monkeypatch.setattr(crypto, "master_key", unavailable)
    with pytest.raises(OSError, match="master key unavailable"):
        is_app_scope_token("app-a", token)


async def test_http_non_ascii_app_signature_preserves_account_fallback(client, account_token):
    row = await _api_app(client, account_token, "Malformed signature app")
    path = f"/apps/{row['id']}/agent/agents"
    invalid = [(b"x-octopus-app-token", b"\xff" * 64)]
    assert (await client.get(path, headers=invalid)).status_code == 401
    invalid.append((b"authorization", b"Bearer " + account_token.encode("ascii")))
    assert (await client.get(path, headers=invalid)).status_code == 200
    assert (await client.get(path, headers=[(b"authorization", b"Bearer " + b"\xff" * 64)])).status_code == 401


@pytest.mark.asyncio
async def test_http_ask_and_conversation_roundtrip(client, account_token):
    row = await _api_app(client, account_token)
    cookies = {"Cookie": f"{applications_mod.APP_TOKEN_COOKIE}={account_token}"}

    resp = await client.post(
        f"/apps/{row['id']}/agent/ask",
        json={"message": "What does it say?", "context": "ARTICLE"},
        headers=cookies,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["reply"] == client.turns.reply
    cid = body["conversation_id"]

    listed = (
        await client.get(f"/apps/{row['id']}/agent/conversations", headers=cookies)
    ).json()
    assert [c["id"] for c in listed] == [cid]

    one = await client.get(
        f"/apps/{row['id']}/agent/conversations/{cid}", headers=cookies
    )
    assert one.status_code == 200
    assert one.json()["id"] == cid

    assert (
        await client.delete(
            f"/apps/{row['id']}/agent/conversations/{cid}", headers=cookies
        )
    ).status_code == 204
    assert (
        await client.get(
            f"/apps/{row['id']}/agent/conversations/{cid}", headers=cookies
        )
    ).status_code == 404


@pytest.mark.asyncio
async def test_http_chat_streams_server_sent_events(client, account_token):
    row = await _api_app(client, account_token)
    async with client.stream(
        "POST",
        f"/apps/{row['id']}/agent/chat",
        json={"message": "hi"},
        headers={"Cookie": f"{applications_mod.APP_TOKEN_COOKIE}={account_token}"},
    ) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert "content-encoding" not in resp.headers
        assert resp.headers["cache-control"] == "no-store"
        text = "".join([chunk async for chunk in resp.aiter_text()])

    names = [ln[len("event: "):] for ln in text.splitlines() if ln.startswith("event: ")]
    assert names[0] == "conversation" and names[-1] == "done"
    payloads = [
        json.loads(ln[len("data: "):]) for ln in text.splitlines()
        if ln.startswith("data: ")
    ]
    # The type is in both places on purpose — either client style works.
    assert payloads[0]["type"] == "conversation"
    assert payloads[-1]["reply"] == client.turns.reply


@pytest.mark.parametrize("endpoint,same_path,competing", [
    ("ask", True, None), ("chat", False, None), ("ask", True, "input"),
    ("ask", True, "archive"), ("chat", False, "archive"),
])
async def test_app_rechecks_original_vault_before_accepting_first_input(
    client, account_token, db, endpoint, same_path, competing, tmp_path, monkeypatch,
):
    from server.wiki.registry import registry

    row = await _api_app(client, account_token)
    agent = await db.get_system_agent()
    vault = tmp_path / "vault"
    vault.mkdir()
    path = 'A "B.md'
    (vault / path).write_text("# Original\n")
    registry.configure(agent["user_id"], vault, agent["id"])
    manager = app_agent_mod.app_agent_manager
    original = manager._register_turn
    runs = capture_model_runs(session_manager, monkeypatch)
    monkeypatch.setattr(session_manager, "start_message", SessionManager.start_message.__get__(session_manager))

    async def switched(*args, **kwargs):
        registered = await original(*args, **kwargs)
        if competing == "input":
            other = await session_manager.start_message(registered[0].id, "Keep this human input")
            await asyncio.wait_for(other.wait(), 5)
        if not same_path:
            (vault / path).unlink()
        registry.configure(agent["user_id"], vault, row["agent_id"] + "-replacement")
        return registered

    monkeypatch.setattr(manager, "_register_turn", switched)
    if competing == "archive":
        close = session_manager._close_original_execution
        reserved, release = asyncio.Event(), asyncio.Event()

        async def concurrent_archive(owner, command):
            if command.reason == "archived":
                result = await close(owner, command)
                reserved.set()
                await release.wait()
                return result
            if command.only_empty_application is None:
                return await close(owner, command)
            archive = asyncio.create_task(session_manager.archive_session(owner.session.id, replace=False))
            try:
                await asyncio.wait_for(reserved.wait(), 5)
                return await close(owner, command)
            finally:
                release.set()
                await asyncio.wait_for(archive, 5)

        monkeypatch.setattr(session_manager, "_close_original_execution", concurrent_archive)
    before = {s["id"] for s in await db.load_sessions(include_archived=True)}
    refused = await client.post(
        f"/apps/{row['id']}/agent/{endpoint}", json={"message": f"/wiki maintain {path}\nCheck title"},
        headers={"Cookie": f"{applications_mod.APP_TOKEN_COOKIE}={account_token}"},
    )
    assert refused.status_code == 422, refused.text
    if competing == "input":
        conversation, = manager.list_conversations(row["id"])
        assert [run.session_id for run in runs] == [conversation["id"]]
        assert await db.session_has_inputs(conversation["id"])
        return
    assert not runs and not manager.list_conversations(row["id"])
    if competing == "archive":
        archived, = [s for s in await db.load_sessions(include_archived=True) if s["id"] not in before]
        assert archived["archived"] and not await db.session_has_inputs(archived["id"])
        return
    assert {s["id"] for s in await db.load_sessions(include_archived=True)} == before


@pytest.mark.parametrize("endpoint", ["ask", "chat"])
async def test_unmatched_app_selection_refuses_before_session_creation(client, account_token, db, endpoint):
    row = await _api_app(client, account_token)
    client.turns.prompts.clear()
    message = '/wiki maintain Library/first.md "Library/A.md\ncontinued.md"'
    before = {s["id"] for s in await db.load_sessions(include_archived=True)}
    refused = await client.post(
        f"/apps/{row['id']}/agent/{endpoint}", json={"message": message},
        headers={"Cookie": f"{applications_mod.APP_TOKEN_COOKIE}={account_token}"},
    )
    assert refused.status_code == 422 and "first line" in refused.text
    assert {s["id"] for s in await db.load_sessions(include_archived=True)} == before
    assert not client.turns.prompts


@pytest.mark.asyncio
async def test_http_refusals_carry_their_status(client, account_token):
    row = await _api_app(client, account_token)
    cookies = {"Cookie": f"{applications_mod.APP_TOKEN_COOKIE}={account_token}"}
    assert (
        await client.post(
            f"/apps/{row['id']}/agent/ask",
            json={"message": "hi", "agent": "nobody"},
            headers=cookies,
        )
    ).status_code == 404
    assert (
        await client.post(
            f"/apps/{row['id']}/agent/ask",
            json={"message": "x" * (app_agent_mod.MAX_MESSAGE_CHARS + 1)},
            headers=cookies,
        )
    ).status_code == 413
    assert (
        await client.post(
            f"/apps/{row['id']}/agent/ask",
            json={"message": "hi", "conversation_id": "nope"},
            headers=cookies,
        )
    ).status_code == 404


@pytest.mark.asyncio
async def test_app_conversations_are_marked_on_the_session_api(client, account_token):
    row = await _api_app(client, account_token)
    body = (
        await client.post(
            f"/apps/{row['id']}/agent/ask",
            json={"message": "hi"},
            headers={"Cookie": f"{applications_mod.APP_TOKEN_COOKIE}={account_token}"},
        )
    ).json()

    sessions = (await client.get("/api/sessions", headers={"Authorization": "Bearer " + account_token})).json()
    conv = next(s for s in sessions if s["id"] == body["conversation_id"])
    # Both fields are what the sidebar filters on.
    assert conv["origin"] == ORIGIN_APP
    assert conv["app_id"] == row["id"]


@pytest.mark.asyncio
async def test_app_id_survives_a_restart(db, apps_root, mgr, am, aam, turns):
    row = await _make_app(am, db)
    out = await aam.ask(row, message="hi")

    reborn = SessionManager()
    await reborn.initialize(db)
    session = reborn.get_session(out["conversation_id"])
    assert session is not None
    assert session.app_id == row["id"]
    assert session.origin == ORIGIN_APP


@pytest.mark.asyncio
async def test_busy_conversation_idle_wait_does_not_block_sibling_or_delete(db, apps_root, mgr, am, aam, turns, monkeypatch):
    row = await _make_app(am, db)
    first = await aam.ask(row, message="first")
    second = await aam.ask(row, message="second")
    first_id, second_id = first["conversation_id"], second["conversation_id"]
    busy = {first_id: True}
    orig_exec = mgr.session_is_executing
    monkeypatch.setattr(mgr, "session_is_executing", lambda s: True if busy.get(s.id) else orig_exec(s))

    waiting = asyncio.create_task(aam.begin_turn(row, conversation_id=first_id, message="follow-up"))
    await asyncio.sleep(0.05)
    assert not waiting.done()

    sibling = await asyncio.wait_for(aam.begin_turn(row, conversation_id=second_id, message="sibling turn"), 1.0)
    await asyncio.wait_for(sibling.done.wait(), 2.0)

    busy[first_id] = False
    resumed = await asyncio.wait_for(waiting, 2.0)
    await asyncio.wait_for(resumed.done.wait(), 2.0)

    # Also verify delete_conversations_for_app is not blocked by an idle wait.
    busy[first_id] = True
    waiting2 = asyncio.create_task(aam.begin_turn(row, conversation_id=first_id, message="follow-up 2"))
    await asyncio.sleep(0.05)
    assert not waiting2.done()
    deleted = await asyncio.wait_for(aam.delete_conversations_for_app(row["id"]), 2.0)
    assert deleted == 2
    busy[first_id] = False
    with pytest.raises(AppAgentError) as exc:
        await asyncio.wait_for(waiting2, 2.0)
    assert exc.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["deleting", "claimed", "cap_full", "shutdown_during_wait", "shutdown_before_entry", "busy_again"])
async def test_begin_turn_rechecks_state_after_idle_wait(db, apps_root, mgr, am, aam, turns, monkeypatch, reason):
    row = await _make_app(am, db)
    first = await aam.ask(row, message="first")
    first_id = first["conversation_id"]
    busy = True
    orig_exec = mgr.session_is_executing
    monkeypatch.setattr(mgr, "session_is_executing", lambda s: True if s.id == first_id and busy else orig_exec(s))

    if reason == "shutdown_before_entry":
        aam.begin_shutdown()
        with pytest.raises(AppAgentError) as exc:
            await aam.begin_turn(row, conversation_id=first_id, message="after shutdown")
        assert exc.value.status_code == 503
        return

    if reason == "busy_again":
        monkeypatch.setattr(app_agent_mod, "IDLE_WAIT_SECONDS", 0.08)

    waiting = asyncio.create_task(aam.begin_turn(row, conversation_id=first_id, message="retry"))
    await asyncio.sleep(0.03)
    assert not waiting.done()

    if reason == "deleting":
        await db.set_application_deletion(row["id"], {"phase": "retiring", "keep_files": False, "error": None})
        busy = False
        expected = 409
    elif reason == "claimed":
        aam._turns[first_id] = app_agent_mod._Turn(session_id=first_id, app_id=row["id"], backend="claude-code")
        busy = False
        expected = 409
    elif reason == "cap_full":
        monkeypatch.setattr(app_agent_mod, "MAX_ACTIVE_TURNS_PER_APP", 1)
        aam._turns["other-conv"] = app_agent_mod._Turn(session_id="other-conv", app_id=row["id"], backend="claude-code")
        busy = False
        expected = 429
    elif reason == "shutdown_during_wait":
        aam.begin_shutdown()
        expected = 503
    else:
        expected = 409

    with pytest.raises(AppAgentError) as exc:
        await asyncio.wait_for(waiting, 2.0)
    assert exc.value.status_code == expected
    busy = False
    aam._turns.clear()


async def test_cancelled_first_conversation_joins_creation_and_reclaims_its_empty_row(
    aam, am, mgr, db, turns, monkeypatch,
):
    row = await _make_app(am, db)
    saved, resume = asyncio.Event(), asyncio.Event()
    create = mgr.create_session

    async def delayed_create(*args, **kwargs):
        session = await create(*args, **kwargs)
        saved.set()
        await resume.wait()
        return session

    monkeypatch.setattr(mgr, "create_session", delayed_create)
    caller = asyncio.create_task(aam.ask(row, message="withdraw before admission"))
    await asyncio.wait_for(saved.wait(), 3)
    caller.cancel()
    await asyncio.sleep(0)
    caller.cancel()
    resume.set()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert not await db.application_conversation_ids(row["id"])
    assert not aam.list_conversations(row["id"]) and not aam.drain_blockers()


@pytest.mark.parametrize("failure", ["receipt", "cancel", "before_start", "driver_wait", "delete"])
async def test_failed_response_observer_keeps_only_the_original_driver_counted(
    db, mgr, am, aam, monkeypatch, caplog, failure, turns,
):
    row = await _make_app(am, db)
    monkeypatch.setattr(app_agent_mod, "MAX_ACTIVE_TURNS_PER_APP", 1)
    driver = asyncio.get_running_loop().create_future()
    response = asyncio.get_running_loop().create_future()

    async def start(session_id, prompt, **kw):
        request = kw["request_id"]
        return replace(accepted_receipt(request), _completion=response,
                       execution=RequestObservation(request, None, driver))

    monkeypatch.setattr(mgr, "start_message", start)
    if failure == "before_start":
        create_task = asyncio.create_task

        def cancel_observer(coro, **kwargs):
            task = create_task(coro, **kwargs)
            if task.get_name().startswith("app-reply-"):
                task.cancel()
            return task

        monkeypatch.setattr(asyncio, "create_task", cancel_observer)
    turn = await aam.begin_turn(row, message="original", observe_stream=True)
    if failure == "before_start":
        monkeypatch.setattr(asyncio, "create_task", create_task)
    observer = turn.observer
    assert observer is not None
    if failure == "receipt":
        response.set_exception(RuntimeError("observer boom"))
    elif failure == "delete":
        await aam.delete_conversation(row["id"], turn.session_id)
    else:
        if failure == "driver_wait":
            response.set_result(accepted_receipt(turn.request_id).completion)
            await asyncio.wait_for(turn.done.wait(), 2)
        observer.cancel()
        observer.cancel()
    await asyncio.gather(observer, return_exceptions=True)
    if failure == "receipt":
        assert any("App reply observer failed" in rec.message for rec in caplog.records)
    assert turn.done.is_set()
    events = [app_sse_event(frame) async for frame in aam.stream_turn(turn)]
    assert events[-1]["type"] == ("done" if failure == "driver_wait" else "error")
    if failure not in {"driver_wait", "delete"}:
        assert events[-1]["status_url"].endswith(turn.request_id)
    if failure != "delete":
        assert aam.list_conversations(row["id"])[0]["running"]
    with pytest.raises(AppAgentError) as refused:
        await aam.begin_turn(row, message="still occupied")
    assert refused.value.status_code == 429
    assert not driver.done()
    driver.set_result(None)
    async with asyncio.timeout(2):
        while aam.drain_blockers():
            await asyncio.sleep(0)
    monkeypatch.setattr(mgr, "start_message", turns.start_message)
    turns.emit = False
    next_turn = await aam.begin_turn(row, message="next", conversation_id=None if failure == "delete" else turn.session_id)
    if not response.done():
        response.set_result(accepted_receipt(turn.request_id).completion)
    await asyncio.sleep(0)
    assert aam.list_conversations(row["id"])[0]["running"]
    assert not next_turn.done.is_set()
    await turns.complete(next_turn)
    assert not aam.drain_blockers()


@pytest.mark.asyncio
async def test_admission_locks_use_weak_references(db, apps_root, mgr, am, aam, turns):
    row = await _make_app(am, db)
    out = await aam.ask(row, message="hi")
    assert out["conversation_id"]
    gc.collect()
    assert row["id"] not in aam._admission_locks
