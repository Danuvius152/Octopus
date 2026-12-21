"""Record optional query execution without grading natural-language answers."""

import asyncio
import hashlib
import json
import shutil
import time
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from server.bg_tasks import BgTaskManager
from server.db.bg_tasks import read_resume_bg_starts
from server.harness import get_harness
from server.models import FinalAnswerRef, TurnOutcome
from server.routers import bg_tasks
from server.runtime_records import CodexAnswerSource
from server.wiki import registry
from server.wiki.extract import TEXT_SUFFIXES, versions
from server.wiki.store import read_status
from tests.wiki_baseline import coverage, returned_ranges
from tests.wiki_cost_probe import source_fingerprint
from tests.wiki_delivery import observe_client
from tests.wiki_usage import round_tokens


def record_event(probe, event):
    if event.get("type") == "result" and event.get("terminal") is True:
        probe.terminal_times[len(probe.last_events)] = time.monotonic()
    probe.last_events.append(event)


async def evaluation_background(manager, monkeypatch, registration):
    if not registration or registration.get("background") is not True:
        return None
    background = BgTaskManager()
    background.bind(manager.db, manager.deliver_bg_result, manager._broadcast, session_mgr=manager)
    monkeypatch.setattr(bg_tasks, "bg_task_manager", background)
    await background.start()
    return background


async def recorded_answer(probe, completion=None, receive=None):
    """Follow only durable producer edges in this isolated evaluation session."""
    sid = probe.last_session_id
    answer = await select_answer(probe, probe.last_request_id, completion)
    pending = [probe.answer_ref] if probe.background is not None else []
    seen = set()
    latest = probe.answer_ref
    if pending:
        probe.input_context["original_answer_ref"] = latest
    while pending:
        parent = pending.pop()
        requests = {parent["input_request_id"], parent["request_id"]}
        async with probe.manager.db.transaction(write=False) as tx:
            starts = await read_resume_bg_starts(tx, sid, requests)
        for caller, tasks in starts.items():
            for task_id in sorted(tasks - seen):
                seen.add(task_id)
                link = {"parent_request_id": caller, "delivery_id": f"bg:{task_id}", "producer": task_id}
                probe.linked_returns.append(link)
                while True:
                    task = await probe.manager.db.get_bg_task(task_id)
                    assert task and task["session_id"] == sid, "background producer missing"
                    link.update(work_id=task["work_id"], status=task["status"], delivery=task["delivery_disposition"])
                    assert not link["delivery"] and link["status"] in {"running", "completed"}, "background result unavailable"
                    if task["status"] == "completed":
                        observed = await probe.manager.source_receipt("bg", link["delivery_id"], session_id=sid)
                        if observed is not None:
                            break
                    await asyncio.sleep(.05)
                target, receipt = observed
                assert target == sid and receipt.accepted and link["status"] == "completed", "return not confirmed"
                link.update(request_id=receipt.request_id)
                settled = await receipt.wait()
                if receive and settled.state == "completed":
                    while not any(e.get("type") == "result" and e.get("request_id") == settled.request_id
                                  for e in probe.last_events):
                        await receive()
                reply = await select_answer(probe, receipt.request_id, settled)
                link["answer_ref"] = probe.answer_ref
                pending.append(probe.answer_ref)
                assert probe.answer_ref["terminal_event"] > parent["terminal_event"], "return precedes parent"
                if probe.answer_ref["terminal_event"] > latest["terminal_event"]:
                    latest, answer = probe.answer_ref, reply
    probe.answer_ref = latest
    assert latest["message_seqs"] and answer.strip(), "missing final answer"
    return answer


async def cancel_input(probe, original):
    """Owner cancellation joins the writer only for the exact execution ID."""
    sid = probe.last_session_id
    try:
        saved = await probe.manager.db.read_session_result(sid, original)
    except Exception:
        await probe.manager.cancel_request(sid, original)
        raise
    target = original
    if saved.input_request_id == original and saved.request_id and saved.missing != "input_unconfirmed":
        target = saved.request_id
    await probe.manager.cancel_request(sid, target)


async def retire_background(probe):
    if probe.background is not None:
        sid = probe.last_session_id
        await probe.background.retire_session(sid)
        # A cancellation can precede discovery of children or siblings.
        # This fixture creates one private session per question.
        for task in await probe.background.list_tasks(sid):
            observed = await probe.manager.source_receipt("bg", f"bg:{task.id}", session_id=sid)
            if observed:
                await cancel_input(probe, observed[1].request_id)


async def select_answer(probe, original, completion):
    """The original input owns the selection, including a recovered execution."""
    sid = probe.last_session_id
    result = await probe.manager.db.read_session_result(sid, original)
    outcome = result.outcome
    actual = result.request_id
    probe.answer_ref = {
        "session_id": sid, "input_request_id": result.input_request_id, "request_id": actual,
        "attempt_id": result.attempt_id, "message_seqs": list(result.message_seqs),
        "terminal": outcome.model_dump(mode="json") if outcome else None, "missing": result.missing,
    }
    assert original and actual and result.input_request_id == original, "input mismatch"
    assert result.missing is None, result.missing
    assert outcome and outcome.request_id == actual and result.operation == "message", "invalid terminal"
    assert outcome.status == "success" and outcome.recording_integrity == "complete", "unsuccessful or incomplete result"
    if completion is not None:
        assert (completion.input_request_id == original and completion.request_id == actual
                and completion.state == "completed" and completion.recording_state == "committed"
                and completion.operation == "message" and completion.outcome == outcome), "completion mismatch"
    assert not any(event.get("type") == "error" for event in probe.last_events), "execution emitted an error"
    terminals = [event for event in probe.last_events if event.get("type") == "result"
                 and event.get("session_id") == sid and event.get("request_id") == actual]
    assert len(terminals) == 1, "missing or duplicate result notification"
    event = terminals[0]
    content = event.get("content")
    assert event.get("terminal") is True and event.get("is_error") is False, "failed notification"
    assert (isinstance(content, dict) and content.get("request_id") == actual and content.get("status") == "success"
            and content.get("operation", "message") == "message"), "conflicting notification"
    if "final_answer" in content:
        assert content["final_answer"] == probe.answer_ref["terminal"].get("final_answer"), "answer reference conflict"
    assert result.attempt_id, "missing execution attempt"
    probe.answer_ref["terminal_event"] = probe.last_events.index(event)
    return result.reply_text()


def guarded_credential(manager, credential_id, home_dir):
    """Check the registered login again at each actual invocation boundary."""
    original = manager._resolve_credential
    expected = Path(home_dir).resolve()

    async def resolve(session, agent, harness):
        assert session.credential_id == credential_id, "registered credential selection changed"
        resolved = await original(session, agent, harness)
        assert resolved and resolved.home_dir and Path(resolved.home_dir).resolve() == expected, "selected credential unavailable; default-login fallback forbidden"
        return resolved

    return resolve


def evaluation_source_fingerprint():
    root = Path(__file__).resolve().parents[1]
    return source_fingerprint() | {
        relative: hashlib.sha256((root / relative).read_bytes()).hexdigest() for relative in (
            'tests/wiki_query_evidence.py', 'tests/wiki_delivery.py', 'tests/wiki_usage.py',
            'tests/callback_api.py', 'tests/test_wiki_query_real.py',
            'tests/test_wiki_chat_real.py', 'tests/test_wiki_baseline_real.py',
        )
    }


def observe_invocations(monkeypatch, probe):
    """Record configured controls and actual CLI flags, without prompts or bearers.

    App Server transmits controls by RPC; its absent CLI model flags stay absent.
    Verified response settings are collected independently from the runtime sink.
    """
    harness = get_harness('codex')
    original = harness.profile.build_turn_argv
    probe.input_context['source_sha256'] = evaluation_source_fingerprint()

    def build(context):
        argv, options = original(context)
        if context.credential is not None:
            controls = [argv[index + 1] for index, value in enumerate(argv[:-1]) if value == '-c'
                        and argv[index + 1].startswith(('model_reasoning_effort=', 'service_tier='))]
            probe.input_context.setdefault('rendered_attempt_profiles', []).append({
                'configured_model': context.model, 'configured_effort': context.reasoning_effort,
                'configured_tier': context.service_tier,
                'model_argument': argv[argv.index('-m') + 1] if '-m' in argv else None,
                'control_arguments': controls,
            })
        return argv, options

    monkeypatch.setattr(harness, 'profile', replace(harness.profile, build_turn_argv=build))


def observe_model_measurements(monkeypatch, probe):
    """Retain verified native response metadata already observed by the runtime."""
    from server.harness.run import HarnessRun

    original_result = probe.manager._handle_result_event
    original_stream = probe.manager._handle_stream_event

    async def record_client(session, attempt, event):
        observe_client(probe, session, attempt, event)
        return await original_stream(session, attempt, event)

    monkeypatch.setattr(probe.manager, "_handle_stream_event", record_client)

    async def record_usage(session, attempt, event):
        if session.id == probe.last_session_id:
            probe.usage_observations.append({
                "session_id": session.id, "request_id": getattr(session._run.settlement, "request_id", None),
                "attempt_id": attempt.attempt_id, "native_thread_id": event.session_id,
                "reused": attempt.reused, "is_error": event.is_error, "raw": deepcopy(event.raw),
            })
        await original_result(session, attempt, event)

    monkeypatch.setattr(probe.manager, "_handle_result_event", record_usage)
    original = HarnessRun.record_measurement

    def record(run, event, *, request_id, attempt_id, include_attempt_clock=False):
        if (run._config.session_id == probe.last_session_id and event.type == 'model_measurement'
                and event.raw.get('kind') in {'codex_response', 'codex_native_usage', 'codex_run'}):
            probe.model_observations.append({
                **deepcopy(event.raw), 'session_id': run._config.session_id, 'request_id': request_id,
                'attempt_id': attempt_id, 'run': run.run_lease_id, 'work_id': run.work_id,
            })
        return original(run, event, request_id=request_id, attempt_id=attempt_id,
                        include_attempt_clock=include_attempt_clock)

    monkeypatch.setattr(HarnessRun, 'record_measurement', record)


def load_registration(path):
    registration = json.loads(Path(path).read_text())
    questions = registration['questions']
    assert 1 <= len(questions) <= 4 and len({item['id'] for item in questions}) == len(questions)
    assert all(isinstance(item['question'], str) and item['question'].strip() for item in questions)
    root = Path(registration['source_root']).resolve(strict=True)
    digest = hashlib.sha256(json.dumps(source_manifest(root), ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    assert digest == registration['source_manifest_sha256'], 'registered source version changed'
    assert isinstance(registration['credential_id'], str) and registration['credential_id']
    profile = registration.get('profile', {'model': 'gpt-6.1-sol', 'reasoning_effort': 'high', 'service_tier': 'default'})
    assert set(profile) == {'model', 'reasoning_effort', 'service_tier'}
    assert all(isinstance(value, str) and value for value in profile.values()), 'explicit model controls required'
    registration['profile'] = profile
    return registration


def copy_registered_sources(registration, destination):
    """Each evaluation owns its source copy; live updates cannot taint later cases."""
    shutil.copytree(registration['source_root'], destination)
    digest = hashlib.sha256(json.dumps(source_manifest(destination), ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    assert digest == registration['source_manifest_sha256'], 'registered sources changed during copy'
    return destination


def source_manifest(root: Path) -> list[dict]:
    """Portable registration digest. Runtime identities belong to the copy."""
    result = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise ValueError("Evaluation corpus must be self-contained")
        if path.suffix.lower() in TEXT_SUFFIXES and path.is_file():
            raw = path.read_bytes()
            result.append({"path": path.relative_to(root).as_posix(), "bytes": len(raw),
                           "sha256": hashlib.sha256(raw).hexdigest()})
    return result


def snapshot(probe, manifest, destination=None):
    texts = {}
    binding = registry.using(probe.user_id) if getattr(probe, "user_id", None) else nullcontext((probe.store, None))
    with binding as (store, _):
        assert store.root.resolve() == probe.root.resolve(), "evaluation vault changed"
        store.synchronize()
        for item in source_manifest(probe.root):
            relative = item["path"]
            path = probe.root / relative
            stat = path.stat()
            raw = path.read_bytes()
            assert hashlib.sha256(raw).hexdigest() == item["sha256"], "source changed during capture"
            if destination:
                target = destination / relative
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                target.write_bytes(raw)
                target.chmod(0o600)
            item.update(vault_id=store.vault_id, registration_generation=store.registration_generation,
                        file_key=store.file_key(stat), modified_ns=stat.st_mtime_ns)
            with store.connect() as db:
                row = db.execute("SELECT * FROM documents WHERE path=?", (relative,)).fetchone()
            assert row is not None, f"Unindexed source: {relative}"
            metadata = json.loads(row["metadata"])
            version = store.text_version(row, metadata)
            status = read_status(version | {"quality": row["quality"]})
            if not metadata.get("resource_error"):
                assert item["sha256"] == version["revision"], f"Source/index mismatch: {relative}"
            item.update(version, status=status, extraction_versions=list(versions(relative, metadata)))
            texts[relative] = row["text"] if status == "ok" else ""
            item["characters"] = len(texts[relative]) if status == "ok" else None
            manifest.append(item)
    return texts


def source_reading(trace, before, texts, expected):
    required = {}
    for item in expected or []:
        path = item["path"]
        required[path] = required.get(path, False) or item.get("full", False)
    ranges = list(returned_ranges(trace))
    documents = {item["path"]: item for item in before}
    result = []
    for path in sorted(set(required) | {doc["path"] for _, doc, _ in ranges}):
        row = {"path": path, "required_full": required.get(path, False)}
        if path not in documents:
            row.update(status="not_frozen", complete=False, missing=None, visibility="unknown", ranges=[])
        else:
            doc = documents[path]
            row.update(doc, **coverage(ranges, doc, texts[path]))
        result.append(row)
    return result


def diagnostic(error):
    return {"type": type(error).__name__, "message": str(error)}


def answering_turn(ref):
    """Use the terminal's proven root, including the legacy Codex reference."""
    outcome = TurnOutcome.model_validate(ref["terminal"])
    answer = outcome.final_answer
    if (outcome.request_id != ref["request_id"] or not answer or not answer.message_seqs
            or answer.message_seqs != ref["message_seqs"]):
        raise ValueError("Missing final answer coordinates")
    if isinstance(answer, FinalAnswerRef):
        if answer.thread_id and answer.turn_id:
            return answer.thread_id, answer.turn_id
    elif answer.attempt_id == ref["attempt_id"] and isinstance(answer.source, CodexAnswerSource):
        return answer.source.root_thread_id, answer.source.root_turn_id
    raise ValueError("Missing answering turn identity")


def review_requests(report):
    """Follow the settled producer links recorded by recorded_answer.

    Either an input or its carrier can start work. Only actual executions
    own deliveries, including reads made on an earlier attempt.
    """
    final = report["answer_ref"]
    original = (report["input_context"] or {}).get("original_answer_ref", final)
    if original["input_request_id"] != report["request_id"] or original["session_id"] != report["session_id"]:
        raise ValueError("Unrelated original request")
    parents = {original["input_request_id"], original["request_id"]}
    executions = {original["request_id"]}
    found = original == final
    for link in report["linked_returns"]:
        ref = link.get("answer_ref")
        if (not ref or link["parent_request_id"] not in parents or link["status"] != "completed" or link.get("delivery")
                or link["request_id"] != ref["input_request_id"] or ref["session_id"] != report["session_id"]):
            raise ValueError("Unrelated return request")
        parents.update((ref["input_request_id"], ref["request_id"]))
        executions.add(ref["request_id"])
        found = found or ref == final
    if not found:
        raise ValueError("Unrelated final answer")
    return executions


def verify_display(ref, requests, delivery, display):
    if (delivery.get("session_id") != ref["session_id"] or delivery.get("request_id") not in requests
            or not delivery.get("attempt_id")):
        raise ValueError("Delivery does not belong to the evaluated question")
    root = answering_turn(ref)
    reader = delivery.get("native_thread_id"), delivery.get("native_turn_id")
    direct = (delivery["request_id"] == ref["request_id"] and delivery["attempt_id"] == ref["attempt_id"]
              and reader == root)
    if direct and "answerer_display" not in display:
        return
    # A reader's transcript cannot establish which parts survived a relay.
    # Cite the answering context independently, or cite a direct reread instead.
    relay = display.get("answerer_display")
    if (not isinstance(relay, dict) or (relay.get("native_thread_id"), relay.get("native_turn_id")) != root
            or not isinstance(relay.get("evidence"), str) or not relay["evidence"].strip()
            or relay["evidence"].strip() == display["evidence"].strip()
            or not isinstance(relay.get("excerpt"), str) or display["text"] not in relay["excerpt"]):
        raise ValueError("Missing independent passage evidence in the answering turn")


def record_review(path, review):
    """Retain the human's decision-time transcript citations apart from transport evidence."""
    raw = path.read_bytes()
    report = json.loads(raw)
    ref = report["answer_ref"]
    if (report["execution_status"] != "success" or not ref or not report["answer"].strip()
            or review.get("report_sha256") != hashlib.sha256(raw).hexdigest() or review.get("answer_ref") != ref):
        raise ValueError("Review requires the exact successful report and final answer reference")
    points = review.get("points")
    if not points or any(point.get("verdict") not in {"pass", "fail", "unknown"}
                         or not point.get("question") or not point.get("reason") for point in points):
        raise ValueError("Each question requires a decision and explanation")
    # Display evidence is an independent human observation. Delivery alone
    # never supplies it, even for the successful attempt.
    ranges = {(index, doc["path"], part["start"], part["end"]): part["content"]
              for index, doc, part in returned_ranges(report["deliveries"])}
    displayed = review.get("displayed", [])
    requests = review_requests(report) if displayed else set()
    for display in displayed:
        start, text = display["start"], display["text"]
        if (display.get("answer_ref") != ref or not isinstance(display.get("evidence"), str) or not display["evidence"].strip()
                or type(start) is not int or not isinstance(text, str) or not text):
            raise ValueError("Missing decision-time observation")
        index = display["delivery"]
        if type(index) is not int or not 0 <= index < len(report["deliveries"]):
            raise ValueError("Missing delivery")
        verify_display(ref, requests, report["deliveries"][index], display)
        if not any(row["path"] == display["path"] and passage["delivery"] == index
                   and passage["start"] <= start < start + len(text) <= passage["end"]
                   and ranges[index, row["path"], passage["start"], passage["end"]].startswith(text, start - passage["start"])
                   for row in report["source_coverage"] for passage in row["ranges"]):
            raise ValueError("Displayed passage does not match the frozen version and delivery")
    verdicts = {point["verdict"] for point in points}
    decision = "fail" if "fail" in verdicts else "unknown" if "unknown" in verdicts else "pass"
    target = path.with_name("review.json")
    with target.open("x") as stream:
        target.chmod(0o600)
        json.dump(review | {"semantic_acceptance": decision}, stream, ensure_ascii=False, indent=2)
    return target


async def collect_evaluation(probe, question: str, *, case_id: str, output: Path, expected_sources=None) -> Path:
    """Capture each observation once. Later failures cannot replace the first."""
    directory = output / hashlib.sha256(case_id.encode()).hexdigest()
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    path = directory / "report.json"
    before, after, reading, secondary = [], [], [], []
    answer, failure, texts = "", None, None
    started = time.monotonic()
    answer_elapsed = None
    asked = False
    try:
        texts = snapshot(probe, before, directory / "sources")
        asked = True
        submitted = time.monotonic()
        selected = await probe.ask(question)
        if not isinstance(selected, str) or not selected.strip() or not getattr(probe, "answer_ref", None):
            raise AssertionError("Missing verified answer reference")
        answer = selected
        endpoint = getattr(probe, "terminal_times", {}).get(probe.answer_ref.get("terminal_event"))
        if endpoint is not None:
            answer_elapsed = endpoint - submitted
    except BaseException as error:
        failure = error

    def failed(error):
        nonlocal failure
        if failure is None:
            failure = error
        else:
            secondary.append(diagnostic(error))

    trace = probe.call_trace if asked else []
    deliveries = []
    if texts is not None:
        try:
            deliveries = probe.deliveries
            reading = source_reading(deliveries, before, texts, expected_sources)
            for source in reading:
                assert not source["required_full"] or source["complete"], (
                    f"Missing full reading: {source['path']} {source['missing']}")
        except Exception as error:
            failed(error)
        try:
            snapshot(probe, after)
            assert before == after, "read-only evaluation changed its source material"
            assert source_manifest(directory / "sources") == [
                {key: item[key] for key in ("path", "bytes", "sha256")} for item in before
            ], "retained source snapshot drifted"
        except Exception as error:
            failed(error)

    report = {
        "schema": "wiki-knowledge-evaluation-v2", "case_id": case_id,
        "question": question, "execution_status": "failed" if failure else "success",
        "input_context": getattr(probe, "input_context", None) if asked else None,
        "semantic_acceptance": "not_reviewed", "failure": diagnostic(failure) if failure else None,
        "secondary_failures": secondary, "session_id": probe.last_session_id if asked else None,
        "request_id": probe.last_request_id if asked else None, "answer": answer,
        "answer_ref": getattr(probe, "answer_ref", None) if asked else None,
        "linked_returns": getattr(probe, "linked_returns", []) if asked else [],
        "source_before": before, "source_snapshot_directory": "sources", "source_after": after,
        "tool_trace": trace, "deliveries": deliveries, "source_coverage": reading, "expected_sources": expected_sources,
        "client_receipts": getattr(probe, "client_receipts", []) if asked else [],
        "normalized_events": probe.last_events if asked else [],
        "elapsed_seconds": time.monotonic() - started,
        "answer_elapsed_seconds": answer_elapsed,
        "timing_scope": "Answer latency runs from ask to the selected terminal notification, including retries and linked returns. Collection also includes snapshot verification.",
        "usage_observations": getattr(probe, "usage_observations", []) if asked else [],
        "native_model_observations": getattr(probe, "model_observations", []) if asked else [],
        "cleanup_failures": getattr(probe, "cleanup_failures", []) if asked else [],
        "USD": None,
        "usage_limit": "Unique responses reconciled with complete App Server runs and snapshots or independent CLI totals. Missing or conflicting evidence stays unknown.",
    }
    report["total_input_plus_output_tokens"] = round_tokens(report)
    try:
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        path.chmod(0o600)
    except Exception as error:
        if failure is None:
            raise
        failure.add_note(f"Report write failed: {error}")
    if failure is not None:
        raise failure
    return path
