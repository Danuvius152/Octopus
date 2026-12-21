"""Optional evaluation reports keep protocol failures and ungraded answers."""

import asyncio
import base64
import hashlib
import json
import uuid
from dataclasses import replace
from types import SimpleNamespace

import pytest

from server.harness import get_harness
from server.harness.events import HarnessCredential
from server.harness.profile import TurnContext
from server.wiki.store import WikiStore
from tests.wiki_query_evidence import (
    collect_evaluation,
    observe_invocations,
    record_review,
)


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "vault"
    root.mkdir()
    store = WikiStore(root, tmp_path / "state", str(uuid.uuid4()), create=True)
    yield store
    store.close()


def probe_for(store, *, answer="A different wording.", failure=None, mutate=False, final_answer=None):
    root = store.root
    (root / "Library").mkdir(parents=True)
    source = root / "Library/example.md"
    source.write_text("# Synthetic source\nOriginal conditions.\n")
    probe = SimpleNamespace(
        root=root, store=store, last_session_id="synthetic-session", last_request_id="synthetic-request",
        last_events=[], deliveries=[], call_trace=[{"operation": "read", "params": {"path": "Library/example.md"},
                                    "response": {"path": "Library/example.md", "revision": "current-test-revision", "start": 0, "end": 40}}],
        usage_observations=[{"raw": {"usage": {"input_tokens": 100}}},
                            {"raw": {"usage": {"input_tokens": 150}}}], ask_count=0,
    )

    async def ask(question):
        probe.ask_count += 1
        probe.answer_ref = dict(session_id=probe.last_session_id, request_id=probe.last_request_id,
                                input_request_id=probe.last_request_id, attempt_id="last", message_seqs=[3],
                                terminal=dict(status="success", request_id=probe.last_request_id, final_answer=final_answer))
        probe.last_events = [{"type": "assistant_text", "content": answer}]
        if mutate:
            source.write_text("Changed during a read-only query.\n")
        if failure:
            raise failure
        probe.last_events.append({"type": "result", "terminal": True, "is_error": False,
                                  "session_id": probe.last_session_id, "request_id": probe.last_request_id})
        return answer

    probe.ask = ask
    return probe, source


@pytest.mark.parametrize("fault", [None, "missing", "conflict", "mismatch", "retry", "child", "unbound",
                                   "missing_retry_run", "missing_run_and_child", "wrong_run"])
async def test_round_usage_checks_unique_responses_against_cumulative_totals(tmp_path, store, fault):
    probe, _ = probe_for(store)
    key = dict(session_id=probe.last_session_id, request_id=probe.last_request_id, attempt_id="last")
    probe.usage_observations = [key | {"native_thread_id": "main", "raw": {}}]
    probe.model_observations = []
    for attempt, thread, inputs, outputs, cumulative in (
        ("retry", "main", 4, 2, (4, 2)), ("last", "main", 7, 3, (11, 5)), ("last", "child", 2, 1, (2, 1)),
    ):
        if fault == "retry" and attempt == "retry":
            continue
        if fault in ("child", "missing_run_and_child") and thread == "child":
            continue
        coordinates = dict(key, attempt_id=attempt, native_thread_id=thread, native_turn_id=attempt + thread,
                           run="lease-" + attempt)
        if thread == "main" and (attempt, fault) not in {("retry", "missing_retry_run"), ("last", "missing_run_and_child")}:
            probe.model_observations.append(dict(
                key, kind="codex_run", attempt_id=attempt, root_thread_id=thread, root_turn_id=attempt + thread,
                run="unrelated" if fault == "wrong_run" else "lease-" + attempt,
                child_turns=int(attempt == "last"), metrics_collection_complete=True,
                metrics_capacity_drops=0, metrics_unavailable=0))
        response = dict(coordinates, kind="codex_response", response_id=attempt + thread, input_tokens=inputs,
                        transport="app-server",
                        output_tokens=outputs, cached_input_tokens=1, reasoning_tokens=1,
                        scope="unbound" if fault == "unbound" else "root" if thread == "main" else "child")
        snapshot = dict(coordinates, kind="codex_native_usage", source="provider_cumulative_snapshot", historical=False,
                        input_tokens=cumulative[0], output_tokens=cumulative[1], total_tokens=sum(cumulative))
        probe.model_observations.extend([response, dict(response), snapshot, dict(snapshot)])
    if fault == "missing":
        del probe.model_observations[-2:]
    if fault == "conflict":
        probe.model_observations[2]["output_tokens"] += 1
    if fault == "mismatch":
        probe.model_observations[-1]["total_tokens"] += 1
    path = await collect_evaluation(probe, "Question", case_id="usage", output=tmp_path / "out")
    assert json.loads(path.read_text())["total_input_plus_output_tokens"] == (19 if not fault else None)


async def test_cli_usage_includes_linked_return_and_first_attempt(tmp_path, store):
    probe, _ = probe_for(store)
    key = dict(session_id=probe.last_session_id, request_id=probe.last_request_id, attempt_id="last")
    initial = dict(key, request_id="launch", attempt_id="first")
    probe.input_context = {"original_answer_ref": initial}
    probe.linked_returns = [{"answer_ref": key}]
    probe.usage_observations = []
    probe.model_observations = []
    for identity in [initial, key]:
        usage = {"input_tokens": 9, "output_tokens": 1}
        probe.usage_observations.append(dict(identity, raw={"usage": usage}))
        probe.model_observations.append(dict(identity, kind="codex_response", native_thread_id="native",
                                             native_turn_id=identity["attempt_id"], response_id=identity["attempt_id"],
                                             scope="root", **usage))
    for expected in [20, None]:
        path = await collect_evaluation(probe, "Question", case_id=str(expected), output=tmp_path / "out")
        assert json.loads(path.read_text())["total_input_plus_output_tokens"] == expected
        probe.usage_observations.pop(0)


async def test_human_review_binds_visible_passage_and_decision_to_unchanged_final(tmp_path, store):
    probe, _ = probe_for(store, answer="Synthetic source.",
                         final_answer=dict(thread_id="root", turn_id="final", message_seqs=[3]))
    probe.deliveries = [dict(operation="read", delivered=True, session_id=probe.last_session_id,
                             native_thread_id="root", native_turn_id="final",
                             request_id=probe.last_request_id, attempt_id="last", response=store.read("Library/example.md"))]
    path = await collect_evaluation(probe, "Constraints?", case_id="review", output=tmp_path / "out")
    raw = path.read_bytes()
    report = json.loads(raw)
    row, = report["source_coverage"]
    assert row["complete"] and row["visibility"] == "unknown"
    observation = dict(delivery=0, path=row["path"], start=19, text="Original conditions.",
                       answer_ref=probe.answer_ref, evidence="Final input transcript, lines 8–9")
    review = dict(report_sha256=hashlib.sha256(raw).hexdigest(), answer_ref=probe.answer_ref,
                  points=[{"question": "Conditions", "verdict": "fail", "reason": "Missing original conditions"}],
                  displayed=[observation])
    with pytest.raises(ValueError):
        record_review(path, review | {"report_sha256": "other"})
    with pytest.raises(ValueError):
        record_review(path, review | {"displayed": [observation | {"answer_ref": probe.answer_ref | {"attempt_id": "earlier"}}]})
    with pytest.raises(ValueError):
        record_review(path, review | {"displayed": [observation | {"start": 18}]})
    saved = json.loads(record_review(path, review).read_text())
    assert saved["semantic_acceptance"] == "fail" and saved["displayed"] == [observation]
    assert path.read_bytes() == raw and report["execution_status"] == "success"


def probe_with_readers(store, *readers):
    root = dict(kind="codex", thread_id="root", turn_id="final", root_thread_id="root", root_turn_id="final")
    probe, _ = probe_for(store, final_answer=dict(version=1, source=root, attempt_id="last", message_seqs=[3]))
    probe.deliveries = [dict(operation="read", delivered=True, session_id=probe.last_session_id,
                             request_id=probe.last_request_id, attempt_id="last", native_thread_id=thread,
                             native_turn_id=turn, response=store.read("Library/example.md"))
                        for thread, turn in readers]
    return probe


@pytest.mark.parametrize("thread,turn,attempt", [
    ("child", "search", "last"), ("root", "earlier", "last"), (None, None, "last"), ("root", "final", "previous"),
])
async def test_other_native_reader_requires_answerer_display_of_exact_passage(tmp_path, store, thread, turn, attempt):
    probe = probe_with_readers(store, (thread, turn))
    probe.deliveries[0]["attempt_id"] = attempt
    path = await collect_evaluation(probe, "Constraints?", case_id="relay", output=tmp_path / "out")
    raw = path.read_bytes()
    row, = json.loads(raw)["source_coverage"]
    assert row["complete"] and row["visibility"] == "unknown"
    display = dict(delivery=0, path=row["path"], start=19, text="Original conditions.",
                   answer_ref=probe.answer_ref, evidence="Reader transcript, lines 8–9")
    review = dict(report_sha256=hashlib.sha256(raw).hexdigest(), answer_ref=probe.answer_ref,
                  points=[dict(question="Conditions", verdict="fail", reason="Missing condition")])
    with pytest.raises(ValueError, match="answering turn"):
        record_review(path, review | {"displayed": [display]})
    relay = dict(native_thread_id="root", native_turn_id="final", evidence="Final input transcript, lines 21–22",
                 excerpt="From the reader: Original conditions.")
    for invalid in (dict(native_thread_id="child"), dict(native_turn_id="earlier"),
                    dict(evidence=display["evidence"]), dict(excerpt="From the reader: Synthetic source.")):
        with pytest.raises(ValueError, match="answering turn"):
            record_review(path, review | {"displayed": [display | {"answerer_display": relay | invalid}]})
    assert not path.with_name("review.json").exists()
    observation = display | {"answerer_display": relay}
    saved = json.loads(record_review(path, review | {"displayed": [observation]}).read_text())
    assert saved["displayed"] == [observation] and path.read_bytes() == raw


@pytest.mark.parametrize("parent", ["launch-carrier", "synthetic-request", "unrelated"])
async def test_background_answer_can_cite_an_earlier_read_only_with_its_own_display(tmp_path, store, parent):
    probe = probe_with_readers(store, ("root", "launch"))
    original = dict(session_id=probe.last_session_id, input_request_id=probe.last_request_id,
                    request_id="launch-carrier", attempt_id="first", message_seqs=[], terminal_event=0,
                    terminal=dict(request_id="launch-carrier", status="success"))
    probe.input_context = {"original_answer_ref": original}
    first, = probe.deliveries
    first.update(request_id="launch-carrier", attempt_id="first")
    probe.deliveries.extend([dict(first, request_id="unrelated"), dict(first, session_id="other"),
                             dict(first, request_id=probe.last_request_id)])
    ask = probe.ask

    async def background_answer(question):
        answer = await ask(question)
        probe.last_events.insert(0, dict(type="result", session_id=probe.last_session_id,
                                         request_id="launch-carrier", terminal=True, is_error=False))
        probe.last_events[-1]["request_id"] = "return-carrier"
        ref = probe.answer_ref
        ref.update(input_request_id="return-input", request_id="return-carrier", terminal_event=2)
        ref["terminal"]["request_id"] = ref["request_id"]
        probe.linked_returns = [dict(parent_request_id=parent, producer="task", delivery_id="bg:task",
                                     status="completed", work_id="work", delivery=None,
                                     request_id="return-input", answer_ref=ref)]
        return answer

    probe.ask = background_answer
    path = await collect_evaluation(probe, "Constraints?", case_id="return", output=tmp_path / "out")
    raw = path.read_bytes()
    report = json.loads(raw)
    ref = report["answer_ref"]
    assert ref == report["linked_returns"][0]["answer_ref"] and ref["request_id"] != report["request_id"]
    review = dict(report_sha256=hashlib.sha256(raw).hexdigest(), answer_ref=ref,
                  points=[dict(question="Conditions", verdict="fail", reason="Missing condition")])
    display = dict(delivery=0, path="Library/example.md", start=19, text="Original conditions.",
                   answer_ref=ref, evidence="Launch transcript, lines 8–9")
    with pytest.raises(ValueError):
        record_review(path, review | {"displayed": [display]})
    relay = dict(native_thread_id="root", native_turn_id="final", evidence="Return input, lines 4–5",
                 excerpt="From the launch: Original conditions.")
    for invalid in (dict(native_turn_id="launch"), dict(excerpt="From the launch: Synthetic source.")):
        with pytest.raises(ValueError):
            record_review(path, review | {"displayed": [display | {"answerer_display": relay | invalid}]})
    observation = display | {"answerer_display": relay}
    if parent == "unrelated":
        with pytest.raises(ValueError, match="Unrelated return"):
            record_review(path, review | {"displayed": [observation]})
        assert not path.with_name("review.json").exists()
        return
    for index in (1, 2, 3):
        with pytest.raises(ValueError):
            record_review(path, review | {"displayed": [observation | {"delivery": index}]})
    saved = json.loads(record_review(path, review | {"displayed": [observation]}).read_text())
    assert saved["displayed"] == [observation] and path.read_bytes() == raw


@pytest.mark.parametrize("reread", [False, True])
async def test_review_can_cite_root_reread_or_leave_visibility_unknown(tmp_path, store, reread):
    readers = [("child", "search")]
    if reread:
        readers.append(("root", "final"))
    probe = probe_with_readers(store, *readers)
    path = await collect_evaluation(probe, "Constraints?", case_id="reread", output=tmp_path / "out")
    raw = path.read_bytes()
    review = dict(report_sha256=hashlib.sha256(raw).hexdigest(), answer_ref=probe.answer_ref,
                  points=[dict(question="Conditions", verdict="unknown", reason="No semantic decision yet")],
                  displayed=[])
    if reread:
        review["displayed"].append(dict(delivery=1, path="Library/example.md", start=19,
                                        text="Original conditions.", answer_ref=probe.answer_ref,
                                        evidence="Final input transcript after reread, lines 18–19"))
    saved = json.loads(record_review(path, review).read_text())
    assert saved["displayed"] == review["displayed"] and saved["semantic_acceptance"] == "unknown"
    assert json.loads(path.read_bytes())["source_coverage"][0]["visibility"] == "unknown"


async def test_secondary_coverage_failure_preserves_first_error_and_partial_report(tmp_path, store):
    probe, _ = probe_for(store, failure=RuntimeError("original"))
    probe.deliveries = [dict(operation="read-many", delivered=True, response={"ranges": [{}]})]
    with pytest.raises(RuntimeError, match="original"):
        await collect_evaluation(probe, "question", case_id="broken", output=tmp_path / "out")
    report = json.loads(next((tmp_path / "out").rglob("report.json")).read_text())
    assert report["secondary_failures"] and report["failure"]["message"] == "original"
    assert not report["answer"]


@pytest.mark.parametrize("change", ["move", "snapshot", "replace"])
async def test_identical_bytes_cannot_hide_a_source_replacement_or_snapshot_drift(tmp_path, store, change):
    probe, source = probe_for(store)
    output = tmp_path / "out"

    async def ask(question):
        probe.answer_ref = {"attempt_id": "attempt"}
        if change == "snapshot":
            next(output.glob("*/sources/Library/example.md")).write_text("changed")
        else:
            raw = source.read_bytes()
            if change == "move":
                source.rename(store.root / "moved.md")
                store.synchronize()
                source.write_bytes(raw)
            else:
                replacement = store.root / "new.md"
                replacement.write_bytes(raw)
                replacement.replace(source)
        return "answer"

    probe.ask = ask
    with pytest.raises(AssertionError, match="changed its source|snapshot drifted"):
        await collect_evaluation(probe, "question", case_id="changed", output=output)


@pytest.mark.parametrize("partial", [False, True])
async def test_disconnected_peer_never_proves_receipt(monkeypatch, partial):
    from server.harness.codex_items import item_events
    from tests import wiki_delivery

    owner = SimpleNamespace(session_id="s", user_id="u", run_lease_id="run")
    monkeypatch.setattr(wiki_delivery, "current_scope", lambda: owner)
    settlement = SimpleNamespace(request_id="q", attempt_id="a")
    session = SimpleNamespace(id="s", _run=SimpleNamespace(settlement=settlement))
    probe = SimpleNamespace(last_session_id="s", user_id="u", call_trace=[], client_receipts=[],
                            manager=SimpleNamespace(get_session=lambda sid: session))
    arguments = {"doc": "sample.md"}
    request = {"method": "tools/call", "id": 7, "params": {"name": "read", "arguments": arguments}}
    body = {"content": "甲😀", "path": "sample.md", "start": 0, "end": 2}
    result = {"content": [{"type": "text", "text": json.dumps(body)}]}
    wire = b"data: " + json.dumps({"jsonrpc": "2.0", "id": 7, "result": result}).encode() + b"\r\n\r\n"

    async def receive():
        return {"type": "http.request", "body": json.dumps(request).encode()}

    async def dropped(message):
        pass  # disconnected Uvicorn transport

    async def app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        await send({"type": "http.response.body", "body": wire[:10], "more_body": True})
        if not partial:
            await send({"type": "http.response.body", "body": wire[10:]})

    await wiki_delivery.WikiDelivery(app, probe)(
        {"method": "POST", "path": "/mcp/wiki/mcp", "headers": []}, receive, dropped)
    call, = probe.call_trace
    assert not wiki_delivery.received_calls(probe)
    assert base64.b64decode(call["wire_base64"]) == (wire[:10] if partial else wire)
    assert call["wire_complete"] is (not partial)
    item = dict(type="mcpToolCall", server="wiki", tool="read", id="tool", arguments=arguments,
                status="completed", error=None, result=result)
    event, = item_events("item/completed", {"item": item}).events
    event.host_tool_key = ("q", "a", "thread", "turn", "tool")
    attempt = SimpleNamespace(attempt_id="a", backend=SimpleNamespace(run_lease_id="other"))
    wiki_delivery.observe_client(probe, session, attempt, event)
    assert not wiki_delivery.received_calls(probe)
    attempt.backend.run_lease_id = "run"
    attempt.attempt_id = "different"
    wiki_delivery.observe_client(probe, session, attempt, event)
    assert not wiki_delivery.received_calls(probe)
    attempt.attempt_id = "a"
    wiki_delivery.observe_client(probe, session, attempt, event)
    deliveries = wiki_delivery.received_calls(probe)
    assert bool(deliveries) is (not partial)
    if not partial:
        assert base64.b64decode(deliveries[0]["source_utf8"][0]["base64"]) == "甲😀".encode()


def test_matching_complete_json_rpc_reply_required_for_each_transport():
    from tests.wiki_delivery import final_result

    body = {"content": "甲😀", "status": "ok"}
    result = {"content": [{"type": "text", "text": json.dumps(body)}]}
    message = {"jsonrpc": "2.0", "id": 7, "result": result}
    wire = json.dumps(message).encode()
    frame = b"event: message\r\ndata: " + wire + b"\r\n\r\n"
    assert final_result(7, "application/json", wire) == body
    assert final_result(7, "text/event-stream", frame) == body
    assert final_result("7", "text/event-stream", frame) is None
    assert final_result(7, "text/event-stream", frame[:-2]) is None
    assert final_result(7, "text/event-stream", frame + frame) is None
    result["structuredContent"] = {"content": "conflict"}
    assert final_result(7, "application/json", json.dumps(message).encode()) is None


@pytest.mark.parametrize("answer", ["A different wording.", "另一种表达方式。", "An answer still requiring semantic review."])
async def test_recorded_execution_does_not_grade_answer_wording(tmp_path, store, answer):
    probe, source = probe_for(store, answer=answer)
    path = await collect_evaluation(probe, "Explain this note.", case_id="case", output=tmp_path / "reports")
    report = json.loads(path.read_text())
    assert report["execution_status"] == "success" and report["semantic_acceptance"] == "not_reviewed"
    assert report["answer"] == answer and report["question"] == "Explain this note."
    assert report["source_before"] == report["source_after"]
    frozen, = report["source_before"]
    assert frozen["id"] and frozen["text_revision"] and frozen["status"] == "ok"
    assert {key: frozen[key] for key in ("path", "bytes", "sha256")} == {
        "path": "Library/example.md", "bytes": len(source.read_bytes()),
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
    }
    assert (path.parent / "sources/Library/example.md").read_bytes() == source.read_bytes()
    assert report["tool_trace"] == probe.call_trace and report["normalized_events"] == probe.last_events
    assert report["usage_observations"] == probe.usage_observations
    assert report["total_input_plus_output_tokens"] is None and report["USD"] is None


@pytest.mark.parametrize("failure", [AssertionError("failed settlement"), asyncio.CancelledError()])
async def test_failed_or_cancelled_execution_preserves_partial_evidence_and_raises(tmp_path, store, failure):
    probe, _ = probe_for(store, answer="Partial text.", failure=failure)
    output = tmp_path / "reports"
    with pytest.raises(type(failure)):
        await collect_evaluation(probe, "Explain this note.", case_id="case", output=output)
    report = json.loads(next(output.rglob("report.json")).read_text())
    assert report["execution_status"] == "failed" and report["semantic_acceptance"] == "not_reviewed"
    assert report["failure"]["type"] == type(failure).__name__ and report["answer"] == ""
    assert report["normalized_events"][0]["content"] == "Partial text."


async def test_read_only_source_change_is_a_mechanical_failure(tmp_path, store):
    probe, _ = probe_for(store, mutate=True)
    output = tmp_path / "reports"
    with pytest.raises(AssertionError, match="changed its source"):
        await collect_evaluation(probe, "Explain this note.", case_id="case", output=output)
    report = json.loads(next(output.rglob("report.json")).read_text())
    assert report["execution_status"] == "failed" and report["source_before"] != report["source_after"]
    retained = next(output.rglob("sources/Library/example.md"))
    assert hashlib.sha256(retained.read_bytes()).hexdigest() == report["source_before"][0]["sha256"]


async def test_existing_report_is_not_overwritten_or_paid_for_again(tmp_path, store):
    probe, _ = probe_for(store)
    args = {"case_id": "case", "output": tmp_path / "reports"}
    path = await collect_evaluation(probe, "Explain this note.", **args)
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        await collect_evaluation(probe, "Explain this note.", **args)
    assert path.read_bytes() == original and probe.ask_count == 1


@pytest.mark.parametrize('complete', [False, True])
async def test_full_read_requirement_is_checked_inside_failure_evidence(tmp_path, store, complete):
    probe, source = probe_for(store)
    text = source.read_text()
    end = len(text) if complete else 5
    probe.deliveries = [{"operation": "read", "delivered": True,
                         "response": store.read("Library/example.md", length=end)}]
    output = tmp_path / 'full-reports'
    operation = collect_evaluation(probe, 'Read all of it', case_id='full-read', output=output,
                                   expected_sources=[{'path': 'Library/example.md', 'full': True}])
    if complete:
        await operation
    else:
        with pytest.raises(AssertionError, match='full reading'):
            await operation
    report = json.loads(next(output.glob('*/report.json')).read_text())
    source_read, = report['source_coverage']
    assert source_read['complete'] is complete
    assert report['execution_status'] == ('success' if complete else 'failed')
    assert report['semantic_acceptance'] == 'not_reviewed'


def test_invocation_evidence_retains_configured_controls_without_prompt_or_bearers(monkeypatch, tmp_path):
    harness = get_harness('codex')
    probe = SimpleNamespace(input_context={})
    observe_invocations(monkeypatch, probe)
    context = TurnContext(prompt='private question', working_dir=str(tmp_path), resume_id=None,
                          system_prompt='token=private-model-instruction', model='gpt-6.1-sol',
                          tool_allow=None, tool_deny=None, mcp_servers=[],
                          credential=HarnessCredential(backend='codex', auth_type='oauth', home_dir=str(tmp_path)),
                          reasoning_effort='max', service_tier='default')
    harness.profile.build_turn_argv(context)
    item, = probe.input_context['rendered_attempt_profiles']
    assert item['configured_model'] == 'gpt-6.1-sol'
    assert item['configured_effort'] == 'max' and item['configured_tier'] == 'default'
    assert item['model_argument'] is None and item['control_arguments'] == []
    assert 'private' not in json.dumps(item)
    probe.input_context['rendered_attempt_profiles'].clear()
    harness.profile.build_turn_argv(replace(context, reasoning_effort='high'))
    assert probe.input_context['rendered_attempt_profiles'][0]['configured_effort'] == 'high'
