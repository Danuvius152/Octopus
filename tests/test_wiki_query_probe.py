"""A partial answer and failed settlement are never successful Wiki evidence."""

import asyncio
import base64
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.models import FinalAnswerRef, TurnOutcome
from server.session_results import SessionResult
from server.wiki.store import WikiStore
from tests.submission import accepted_receipt
from tests.test_wiki_query_real import QueryProbe
from tests.wiki_query_evidence import collect_evaluation


class ReplayManager:
    def __init__(self, scenario):
        self.scenario = scenario
        self.callbacks = {}
        self.db = self

    async def read_session_result(self, session_id, input_request_id):
        assert session_id == "synthetic-session" and input_request_id == self.original
        ref = FinalAnswerRef(thread_id="thread", turn_id="turn", message_seqs=[4])
        outcome = TurnOutcome(request_id=self.actual, status="success", final_answer=ref)
        return SessionResult(input_request_id, self.actual, outcome, "attempt", ("Replay segment B.",),
                             missing="answer_reference_invalid" if self.scenario == "invalid" else None,
                             message_seqs=(4,))

    async def create_session(self, *args, **kwargs):
        return SimpleNamespace(id="synthetic-session")

    def on_broadcast(self, key, callback):
        self.callbacks[key] = callback

    def remove_broadcast(self, key):
        del self.callbacks[key]

    async def cancel_request(self, session_id, request_id):
        assert request_id == self.original

    async def start_message(self, session_id, question, *, wiki_mode, request_id):
        assert wiki_mode == "read"
        self.original = request_id
        self.actual = "recovered" if self.scenario == "recovery" else request_id
        async for event in self.events(session_id, self.actual):
            for callback in tuple(self.callbacks.values()):
                await callback(deepcopy(event))
        receipt = accepted_receipt(request_id)
        completion = replace(receipt.completion, request_id=self.actual,
                             outcome=(await self.read_session_result(session_id, request_id)).outcome)
        future = asyncio.get_running_loop().create_future()
        future.set_result(completion)
        return replace(receipt, _completion=future)

    async def events(self, session_id, request_id):
        yield {"type": "assistant_text", "session_id": session_id, "content": "Replay segment A."}
        yield {"type": "assistant_text", "session_id": session_id, "content": "Replay segment B."}
        final = {"type": "result", "session_id": session_id, "request_id": request_id,
                 "terminal": True, "is_error": False,
                 "content": {"status": "success", "request_id": request_id}}
        if self.scenario == "missing":
            return
        if self.scenario in {"failed", "interrupted"}:
            final["content"]["status"] = self.scenario
            final["is_error"] = True
        elif self.scenario == "failed-status-only":
            final["content"]["status"] = "failed"
        elif self.scenario == "error-flag-only":
            final["is_error"] = True
        elif self.scenario == "nonterminal":
            final["terminal"] = False
        elif self.scenario == "other-session":
            final["session_id"] = "another-session"
        elif self.scenario == "other-request":
            final["request_id"] = "another-request"
        elif self.scenario == "other-content-request":
            final["content"]["request_id"] = "another-request"
        elif self.scenario == "error-event":
            yield {"type": "error", "session_id": session_id, "content": "error before settlement"}
        elif self.scenario == "recovery":
            yield {"type": "recovery", "session_id": session_id, "content": {"provider_code": "server_overloaded"}}
        yield final
        if self.scenario == "duplicate":
            yield deepcopy(final)


@pytest.mark.parametrize("scenario", ["failed", "interrupted", "failed-status-only",
                                    "error-flag-only", "missing", "duplicate", "nonterminal",
                                    "other-session", "other-request", "other-content-request", "error-event", "invalid"])
async def test_failed_or_unsettled_turn_cannot_pass_on_partial_answer(scenario):
    probe = QueryProbe(ReplayManager(scenario), "synthetic-agent", Path("/tmp/synthetic-vault"))
    with pytest.raises(AssertionError):
        await probe.ask("Return the replay segments.")
    assert probe.last_events and probe.last_session_id == "synthetic-session"


@pytest.mark.parametrize("scenario", ["success", "recovery"])
async def test_successful_settlement_retains_auditable_recovery_and_request(scenario):
    probe = QueryProbe(ReplayManager(scenario), "synthetic-agent", Path("/tmp/synthetic-vault"))
    assert await probe.ask("Return the replay segments.") == "Replay segment B."
    assert probe.answer_ref["input_request_id"] == probe.last_request_id
    assert probe.answer_ref["request_id"] == probe.last_events[-1]["content"]["request_id"]
    assert probe.answer_ref["message_seqs"] == [4]
    assert any(event["type"] == "recovery" for event in probe.last_events) is (scenario == "recovery")


@pytest.mark.parametrize("early_receipt", [False, True])
async def test_identical_concurrent_reads_preserve_receipts_without_guessing_rpc(
    tmp_path, monkeypatch, early_receipt, request,
):
    from server.harness.codex_items import item_events
    from tests import wiki_delivery

    root = tmp_path / "vault"
    root.mkdir()
    store = WikiStore(root, tmp_path / "state", "1" * 32, create=True)
    request.addfinalizer(store.close)
    (store.root / "sample.md").write_text("甲😀")
    owner = SimpleNamespace(session_id="s", user_id=None, run_lease_id="run")
    monkeypatch.setattr(wiki_delivery, "current_scope", lambda: owner)
    session = SimpleNamespace(id="s", _run=SimpleNamespace(settlement=SimpleNamespace(request_id="q", attempt_id="a")))
    attempt = SimpleNamespace(attempt_id="a", backend=SimpleNamespace(run_lease_id="run"))
    probe = QueryProbe(SimpleNamespace(get_session=lambda sid: session), "agent", store.root,
                       last_session_id="s", last_request_id="q")
    probe.store = store
    arguments = {"doc": "sample.md"}
    body_sent = asyncio.Event()
    release = asyncio.Event()

    async def ask(question):
        result = {"content": [{"type": "text", "text": json.dumps(store.read("sample.md"))}]}

        def receipt(thread):
            item = dict(type="mcpToolCall", server="wiki", tool="read", id="item", arguments=arguments,
                        status="completed", error=None, result=result)
            event, = item_events("item/completed", {"item": item}).events
            event.host_tool_key = ("q", "a", thread, "turn-" + thread, "item")
            wiki_delivery.observe_client(probe, session, attempt, event)

        async def app(scope, receive, send):
            rpc = json.loads((await receive())["body"])
            payload = json.dumps({"jsonrpc": "2.0", "id": rpc["id"], "result": result}).encode()
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": payload, "more_body": True})
            if rpc["id"] == 2:
                body_sent.set()
                await release.wait()
            await send({"type": "http.response.body", "body": b""})

        async def wire(number):
            async def receive():
                rpc = {"method": "tools/call", "id": number, "params": {"name": "read", "arguments": arguments}}
                return {"type": "http.request", "body": json.dumps(rpc).encode()}

            async def send(message):
                pass

            await wiki_delivery.WikiDelivery(app, probe)(
                {"method": "POST", "path": "/mcp/wiki/mcp", "headers": []}, receive, send)

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(wire(2))
            await asyncio.wait_for(body_sent.wait(), 2)
            await wire(1)
            if early_receipt:
                receipt("child")  # The first wire write was dropped. The other stream is still closing.
            release.set()
        if not early_receipt:
            receipt("root")
            receipt("child")
        receipt("child")  # repeated observation of the same native item
        probe.answer_ref = dict(session_id="s", request_id="q", attempt_id="a")
        return "Answer"

    probe.ask = ask
    path = await collect_evaluation(probe, "Question", case_id="parallel", output=tmp_path / "reports")
    report = json.loads(path.read_text())
    count = 1 if early_receipt else 2
    assert probe.reads() == [("sample.md", 0, 2)] * count
    assert [call["rpc_id"] for call in report["tool_trace"]] == [2, 1]
    assert all(call["wire_complete"] and not call.get("delivered") for call in report["tool_trace"])
    assert len(report["deliveries"]) == count
    for row in report["deliveries"]:
        assert row["wire_call"] is None and row["matching_wire_calls"] == [0, 1]
        assert base64.b64decode(row["source_utf8"][0]["base64"]) == "甲😀".encode()
    assert [(row["native_thread_id"], row["native_turn_id"]) for row in report["deliveries"]] == [
        ("root", "turn-root"), ("child", "turn-child")][-count:]
    coverage, = report["source_coverage"]
    assert coverage["complete"] and coverage["duplicate_characters"] == 2 * (count - 1)
    assert [part["delivery"] for part in coverage["ranges"]] == list(range(count))
    assert coverage["visibility"] == "unknown"
