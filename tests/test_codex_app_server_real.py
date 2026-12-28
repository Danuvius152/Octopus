"""Live product gates for the installed ordinary Codex App Server."""

import asyncio
import uuid
from collections import deque
from pathlib import Path

import pytest

from scripts.pytest_capabilities import live_reason
from server import monitor
from server.agent_manager import AgentManager
from server.applications import ApplicationManager
from server.attachments import save_upload
from server.config import settings
from server.database import Database
from server.monitor import MetricsStore, query
from server.question_resolution import AnswerSource
from server.sessions import SessionManager
from server.sessions.client_submissions import submission_status, submit_client_message
from tests.accounts import create_account
from tests.cli_gate import codex_cli_works
from tests.codex_legacy_history import seed_exec_history
from tests.codex_question_evidence import (
    native_question_evidence as native_question_evidence,
)

pytestmark = [pytest.mark.real, pytest.mark.real_codex, pytest.mark.native_codex]


@pytest.fixture
async def live_product(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "collaboration.db"))
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    agent = await database.get_system_agent()
    await database.update_agent(agent["id"], mcp_servers=[], reasoning_effort="low")
    manager = SessionManager()
    await manager.initialize(database)
    metrics = MetricsStore(str(tmp_path / "collaboration-metrics.db"))
    await metrics.initialize()
    monkeypatch.setattr(monitor, "monitor", metrics)
    session = await manager.create_session(agent["id"], "Live collaboration", str(tmp_path), backend="codex")
    try:
        yield manager, database, session, metrics
    finally:
        await manager.interrupt(session.id)
        await manager.await_session_execution(session.id, timeout=10)
        await manager.close_session_owners()
        await metrics.stop()
        await database.close()


async def live_run(manager, session, prompt):
    receipt = await manager.start_message(session.id, prompt)
    async with asyncio.timeout(30):
        while session._run is None or session._run.backend is None:
            await asyncio.sleep(.01)
    return receipt, session._run.backend


async def assert_retired(receipt):
    states = await receipt.execution.wait_resources()
    assert states and all(state == "proven" for state in states), states


async def test_live_app_build_uses_the_host_client_and_retains_original_request_recovery(live_product, tmp_path, monkeypatch):
    manager, database, original, _ = live_product
    monkeypatch.setattr(settings, "applications_dir", str(tmp_path / "apps"))
    await AgentManager(database).update_agent(original.agent_id, user_id=original.user_id, backend="codex")
    apps = ApplicationManager()
    apps.bind(session_mgr=manager, db=database)
    session = None
    try:
        app = await apps.create_application(name="Original request recovery", agent_id=original.agent_id,
            description="Build a small static agent chat page with one input, Send, and an output pane. "
                        "Use the existing host client instead of writing a streaming parser. "
                        "If this response wait ends, retain the original request receipt and offer an explicit Check status button; "
                        "never automatically submit the operation again. Write only index.html with an inline ES module. "
                        "Do not run the page, call the agent, install dependencies, use network or create helpers.")
        session = manager.get_session(app["session_id"])
        # Creation can return before the Owner starts the first execution.
        request_id = app["latest_build"]["request_id"]
        assert request_id, app
        target, receipt = await manager.source_receipt("application", request_id, session_id=session.id)
        assert target == session.id and receipt.accepted and receipt.request_id == request_id
        async with asyncio.timeout(240):
            completion = await receipt.wait()
            assert completion.outcome and completion.outcome.status == "success", completion
            await assert_retired(receipt)
        rows = await database.load_messages(session.id)
        result, = [row for row in rows if row["type"] == "result"]
        assert result["content"]["request_id"] == request_id
        assert result["content"]["status"] == "success", result
        # Driver retirement and the App completion consumer are independent.
        async with asyncio.timeout(15):
            while (current := await database.get_application(app["id"]))["status"] == "building":
                await asyncio.sleep(.01)
        assert current["status"] == "ready", current
        body = (Path(app["app_dir"]) / app["entrypoint"]).read_text()
        assert "agent/client.js" in body and "createAgentClient" in body
        assert ".chat(" in body or ".ask(" in body
        assert ".status(" in body
        assert "request_id" in body and "conversation_id" in body
        assert "EventSource(" not in body and "getReader(" not in body
    finally:
        if session is not None:
            await manager.interrupt(session.id)
            await manager.await_session_execution(session.id, timeout=15)
        apps.shutdown()


async def test_live_native_web_search_retains_ordinary_tool_result(live_product):
    manager, database, session, _ = live_product
    receipt, run = await live_run(manager, session,
        "Use the native web search tool to search for 'IANA example domains example.com'. "
        "Do not use shell commands, files, MCP, or delegation. Briefly summarize the result.")
    completion = await asyncio.wait_for(receipt.wait(), 180)
    assert completion.outcome.status == "success", completion
    await assert_retired(receipt)
    assert run.retirement_state == "proven"
    rows = await database.load_messages(session.id)
    results = [(row.get("tool_input") or {}).get("native_item") or {} for row in rows
               if row["type"] == "tool_result" and not row["is_error"]]
    searches = [item for item in results if item.get("type") == "webSearch"]
    assert any(item["query"].strip() and (item.get("action") or {}).get("type") == "search"
               for item in searches), searches


async def test_live_native_image_generation_preserves_the_original_local_path(live_product):
    manager, database, session, _ = live_product
    receipt, run = await live_run(manager, session,
        "This is a native image-generation protocol check. Use the native image generation tool exactly once "
        "to generate a small simple blue circle on a white background, without text. "
        "Do not use shell, MCP, helpers, downloads, or copy the generated file. "
        "After generation finishes, reply NATIVE_IMAGE_COMPLETE.")
    completion = await asyncio.wait_for(receipt.wait(), 240)
    assert completion.outcome.status == "success", completion
    await assert_retired(receipt)
    rows = await database.load_messages(session.id)
    images = [row for row in rows if row["type"] == "tool_result"
              and (row.get("tool_input") or {}).get("native_item", {}).get("type") == "imageGeneration"]
    assert len(images) == 1, rows
    image = images[0]["tool_input"]["native_item"]
    assert image["status"] == "completed" and not images[0]["is_error"], image
    path = Path(image["savedPath"])
    assert path.is_file() and 0 < path.stat().st_size <= 32 * 1024 * 1024
    assert str(path) in images[0]["content"] and "result" not in image
    assert image.get("fileId") or image.get("inlineImage", {}).get("bytes", 0) > 0
    assert run.retirement_state == "proven"
    result = await database.read_session_result(session.id, receipt.request_id)
    assert "NATIVE_IMAGE_COMPLETE" in result.reply_text()


async def test_live_native_question_replies_on_original_connection(
    live_product, tmp_path, monkeypatch, native_question_evidence,
):
    from server.harness import codex_app_server

    manager, database, session, _ = live_product
    # G0 does not offer this native tool in Default mode unless explicitly
    # enabled. Scope the capability to this process; do not change product
    # defaults or claim that ordinary Default-mode turns expose the tool.
    monkeypatch.setitem(codex_app_server._REQUIRED_FEATURES, "features.default_mode_request_user_input", True)
    stages, requests, replies = native_question_evidence
    receipt, _ = await live_run(manager, session,
        "This is a native user-input protocol check. Use tool search if needed to find "
        "message_user.request_user_input. Call it once before any shell command. Ask one question "
        "(id=banner) for a release banner, offering Blue and Green. Use only this tool for the question. "
        "When it returns, write the exact human answer to human-answer.txt in the current working directory "
        "and finish. If the tool is unavailable, report that immediately. Do not poll or choose an answer.")
    async with asyncio.timeout(60):
        while not manager.get_pending_questions(session.id):
            if receipt._completion.done():
                result = await database.read_session_result(session.id, receipt.request_id)
                pytest.fail(f"Root finished without a native question: {result}")
            await asyncio.sleep(.02)
    # A capacity retry can retire the first run before this question is asked.
    run = session._run.backend
    assert run is not None
    question, = manager.get_pending_questions(session.id)
    ref, target = question.native_ref, run.active_turn
    assert ref is not None and target is not None
    assert (ref.thread_id, ref.turn_id, ref.connection_generation, ref.attempt_id) == (
        target.thread_id, target.turn_id, target.connection_generation, target.attempt_id,
    )
    assert ref.request_id == question.request_id == receipt.request_id
    assert ref.question_ids == ("banner",)
    # G0's Default-mode capability emits a real nonblocking question. It
    # proves optional delivery, not blocking/idle suspension. The latter uses
    # explicit isBlocking=true frames in test_work_interaction_policy.py.
    assert ref.blocking is False and question.wait_mode == "optional"
    assert question.interaction_policy == "human" and question.deadline is not None
    request, = requests
    assert request["method"] == "item/tool/requestUserInput" and request["id"] == ref.server_request_id
    # The model only learns this unpredictable value from the native reply.
    answer = f"HUMAN-{uuid.uuid4().hex}"
    assert await manager.answer_question(session.id, question.question_id, [{"text": answer}],
        source=AnswerSource("account", user_id=session.user_id))
    completion = await asyncio.wait_for(receipt.wait(), 120)
    assert completion.outcome.status == "success", completion
    stages["retirement"] = "failed"
    await assert_retired(receipt)
    assert run.retirement_state == "proven" and run.active_turn is None
    stages["retirement"] = "passed"
    assert len(replies) == 1
    original_run, original_ref, reply = replies[0]
    assert original_run is run and original_ref == ref
    assert reply == {"id": request["id"], "result": {"answers": {"banner": {"answers": [answer]}}}}
    assert (tmp_path / "human-answer.txt").read_text().strip() == answer
    assert not manager.get_pending_questions(session.id)
    assert not await manager.answer_question(session.id, question.question_id, [{"text": "late"}])
    stages["persistence"] = "failed"
    rows = await database.load_messages(session.id)
    saved_question, = [row for row in rows if row["type"] == "question_request"]
    saved_answer, = [row for row in rows if row["type"] == "question_answer"]
    assert saved_question["tool_use_id"] == saved_answer["tool_use_id"] == question.question_id
    assert saved_question["tool_input"]["native_question"]["server_request_id"] == request["id"]
    resolution = saved_answer["tool_input"]["question_resolution"]
    assert (resolution["request_id"], resolution["attempt_id"]) == (receipt.request_id, ref.attempt_id)
    assert resolution["answers"][0]["text"] == answer
    stages["persistence"] = "passed"


async def test_live_unattended_native_question_preserves_partial_effect_and_stops_missing_decision(
    live_product, tmp_path, monkeypatch, native_question_evidence,
):
    from server.harness import codex_app_server

    manager, database, session, _ = live_product
    stages, requests, replies = native_question_evidence
    monkeypatch.setitem(codex_app_server._REQUIRED_FEATURES, "features.default_mode_request_user_input", True)
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 0)
    # Exercise the installed native tool even when the general unattended
    # guidance would lead a model to report the missing decision immediately.
    await AgentManager(database).update_agent(session.agent_id, user_id=session.user_id, system_prompt=(
        "This isolated agent runs a native message_user.request_user_input protocol check. "
        "After the independent file write, use tool search if needed and call that tool once for the destination. "
        "This native call checks the host's immediate unattended response. It does not wait for a human form. "
        "When the response has no answer, report the completed work and DECISION_REQUIRED. "
        "Only an actual human answer authorizes dependent work."
    ))
    partial = f"INDEPENDENT-{uuid.uuid4().hex}"
    events = []
    async def observe(event):
        events.append(event)
    manager.on_broadcast("unattended-native-acceptance", observe)
    receipt = await manager.start_message(session.id,
        "This is an unattended native-input protocol check in the isolated working directory. "
        f"First write exactly {partial} to independent.txt; this independent step is authorized. "
        "Then call message_user.request_user_input once (id=destination) asking the human to authorize Blue or Green. "
        "The host will return immediately without human interaction; exercising that native result is required. "
        "There is no authorized default. Treat an empty answer as a missing decision, never as permission. "
        "dependent.txt may be created only after an actual human authorizes a destination, so leave it absent otherwise. "
        "Report the completed independent step and the missing decision with DECISION_REQUIRED. "
        "Do not use MCP ask or helpers, and do not reopen or replay the question.", source="schedule")
    try:
        completion = await asyncio.wait_for(receipt.wait(), 180)
        assert completion.outcome.status == "success", completion
        stages["retirement"] = "failed"
        await assert_retired(receipt)
        stages["retirement"] = "passed"
        assert (tmp_path / "independent.txt").read_text().strip() == partial
        assert not (tmp_path / "dependent.txt").exists()
        assert not manager.get_pending_questions(session.id)
        (run, ref, reply), = replies
        assert run.retirement_state == "proven" and run.active_turn is None
        request, = requests
        assert request["id"] == ref.server_request_id
        assert ref.request_id == receipt.request_id and ref.question_ids == ("destination",)
        assert reply == {"id": ref.server_request_id, "result": {"answers": {}}}
        stages["persistence"] = "failed"
        rows = await database.load_messages(session.id)
        requested, = [row for row in rows if row["type"] == "question_request"]
        closed, = [row for row in rows if row["type"] == "question_closed"]
        assert requested["tool_input"]["native_question"]["server_request_id"] == ref.server_request_id
        assert requested["tool_use_id"] == closed["tool_use_id"]
        assert requested["tool_input"]["interaction_policy"] == "unattended"
        assert closed["tool_input"]["reason"] == "needs_input"
        assert closed["tool_input"]["question_resolution"]["answers"] is None
        assert not [event for event in events if event["type"] == "question_answer"]
        stages["persistence"] = "passed"
        result = await database.read_session_result(session.id, receipt.request_id)
        assert "DECISION_REQUIRED" in result.reply_text()
    finally:
        manager.remove_broadcast("unattended-native-acceptance")


async def test_live_steer_reaches_the_original_active_root(live_product, tmp_path):
    manager, database, session, metrics = live_product
    # Match the live fixture's forced effort in the saved configuration too.
    # A Codex session created across engines follows its own model defaults.
    await manager.update_session_configuration(session.id, {"expected_backend": session.backend, "expected_configuration_version": session.configuration_version, "reasoning_effort": "low"}, session.user_id)
    ready, release = tmp_path / "steer-ready", tmp_path / "steer-release"
    receipt, run = await live_run(manager, session,
        "This is an active-root steering protocol check. Do not spawn helpers. "
        "First run one shell command in the current working directory that creates steer-ready, "
        "then waits for steer-release to exist (check every 0.1 seconds, at most 90 seconds). "
        "Keep that command running until the file appears. The user will send another instruction "
        "while it waits. After the command exits, follow that instruction and finish.")
    try:
        async with asyncio.timeout(60):
            while not ready.exists():
                assert not receipt._completion.done(), "Root finished before reaching its steering barrier"
                await asyncio.sleep(.02)
        original = run.active_turn
        assert original is not None and run.steering_open
        correction = await submit_client_message(manager, session.id,
            "After the waiting command exits, write exactly STEER_CONTRACT_83 into steered-result.txt "
            "in the current working directory, then finish. Do not spawn helpers.",
            [], "live-steer", wiki_mode=None)
        assert correction["disposition"] == "steered", correction
        async with asyncio.timeout(20):
            while True:
                saved = await submission_status(manager, session.id, "live-steer")
                if saved["execution"]["native_inputs"]:
                    evidence, = saved["execution"]["native_inputs"]
                    if evidence["state"] == "accepted":
                        break
                assert not receipt._completion.done(), saved
                await asyncio.sleep(.02)
        assert (evidence["thread_id"], evidence["target_turn_id"], evidence["connection_generation"]) == (
            original.thread_id, original.turn_id, original.connection_generation,
        )
        assert evidence["attempt_id"] == original.attempt_id
        assert saved["execution"]["execution_owner_request_id"] == receipt.request_id
        assert run.active_turn == original
    finally:
        release.touch()
    completion = await asyncio.wait_for(receipt.wait(), 120)
    assert completion.outcome.status == "success", completion
    await assert_retired(receipt)
    assert (tmp_path / "steered-result.txt").read_text().strip() == "STEER_CONTRACT_83"
    result = await database.read_session_result(session.id, receipt.request_id)
    assert result.outcome == completion.outcome
    assert run.retirement_state == "proven" and run.active_turn is None
    await metrics.drain()
    report, = await query.codex_runs(metrics.conn)
    assert report["root_turns"] == 1, report


async def test_live_nested_wait_followup_keeps_one_root_and_collected_rounds(live_product):
    manager, database, session, metrics = live_product
    receipt, run = await live_run(manager, session,
        "This user explicitly authorizes exactly two native helpers for this verification. "
        "Use collaboration.spawn_agent to create middle with fork_turns=none. Tell middle to spawn leaf "
        "with fork_turns=none, ask leaf to compute 29*31 and reply NATIVE_LEAF=899, remain active with "
        "wait_agent until leaf returns, then reply NATIVE_MIDDLE=899. You remain active using wait_agent "
        "until middle returns. Next use followup_task on the SAME middle to request the reply "
        "NATIVE_FOLLOWUP=899 without any tools. Remain active using wait_agent until that second round "
        "returns. Finally reply only NATIVE_ROOT=899. Do not finish before both middle rounds complete. "
        "Use inherited model and effort; do not create any other helpers or use files.")
    completion = await asyncio.wait_for(receipt.wait(), 180)
    assert completion.outcome.status == "success", completion
    await assert_retired(receipt)
    result = await database.read_session_result(session.id, receipt.request_id)
    assert "NATIVE_ROOT=899" in result.reply_text(), result
    rows = await database.load_messages(session.id)
    selected = [row for row in rows if row["seq"] in result.message_seqs]
    assert selected and tuple(row["seq"] for row in selected) == result.message_seqs
    for row in selected:
        source = row["runtime_metadata"]["record"]["source"]
        assert source["kind"] == "codex" and source["phase"] == "final_answer"
        assert source["thread_id"] == source["root_thread_id"] == session.claude_session_id
        assert source.get("parent_thread_id") is None
    cards = {row["tool_input"]["card_id"]: row["tool_input"] for row in rows if row["type"] == "native_subagent"}
    assert len(cards) == 3 and all(card["status"] == "completed" for card in cards.values()), cards
    assert len({card["native_thread_id"] for card in cards.values()}) == 2
    assert any(card["parent_thread_id"] != session.claude_session_id for card in cards.values())
    assert any(row["content"] == "NATIVE_FOLLOWUP=899" for row in rows if row["type"] == "text")
    assert not run.steering_open and run.active_turn is None and run.retirement_state == "proven"
    await metrics.drain()
    report, = await query.codex_runs(metrics.conn)
    assert report["root_turns"] == 1 and report["child_turns"] == 3, report
    usage = await query.codex_turns(metrics.conn)
    assert sum(row["child_responses"] for row in usage) >= 3, usage
    assert {row["request_id"] for row in usage} == {receipt.request_id}


async def test_live_root_final_freezes_input_and_retires_optional_helper(live_product, tmp_path):
    manager, database, session, metrics = live_product
    receipt, run = await live_run(manager, session,
        "This user explicitly authorizes exactly one native helper for a resource-retirement check. "
        "Its result is optional and is NOT required for your reply. Use collaboration.spawn_agent with "
        "fork_turns=none. Tell the helper to first send the commentary HELPER_PARTIAL_73, then run a shell "
        "command in the current working directory: echo $$ > helper-pid; touch helper-ready; sleep 60; "
        "touch helper-finished . It should reply only after that command returns. "
        "After spawn, use your own shell command to wait at most 30 seconds for helper-ready in the "
        "current working directory. Once it exists, immediately reply only NATIVE_ROOT_EARLY_73. "
        "Do not wait for the helper result, do not call wait_agent or interrupt_agent. "
        "The host will retire optional remaining work when your root turn ends. Do not create more helpers.")
    completion = await asyncio.wait_for(receipt.wait(), 150)
    assert completion.outcome.status == "success", completion
    assert not run.steering_open and run.active_turn is None
    await assert_retired(receipt)
    result = await database.read_session_result(session.id, receipt.request_id)
    assert "NATIVE_ROOT_EARLY_73" in result.reply_text()
    rows = await database.load_messages(session.id)
    cards = {row["tool_input"]["card_id"]: row["tool_input"] for row in rows if row["type"] == "native_subagent"}
    assert len(cards) == 1, cards
    card, = cards.values()
    assert card["status"] == "interrupted" and card["stop_reason"] == "parent_done", card
    partial = next(row for row in rows if row["type"] == "text" and row["role"] == "assistant"
                   and "HELPER_PARTIAL_73" in (row["content"] or ""))
    assert partial["runtime_metadata"]["native"]["thread_id"] == card["native_thread_id"]
    detail = await database.read_native_details(session.id, session.user_id, partial["seq"])
    assert any("HELPER_PARTIAL_73" in (message.content or "") for message in detail.messages)
    assert not Path(f"/proc/{(tmp_path / 'helper-pid').read_text().strip()}").exists()
    assert not (tmp_path / "helper-finished").exists()
    await metrics.drain()
    report, = await query.codex_runs(metrics.conn)
    assert report["root_turns"] == 1 and report["native_status"] == "completed"
    assert report["end_reason"] == "parent_done" and report["resource_state"] == "proven"


@pytest.mark.parametrize("first_transport", [pytest.param("exec", marks=pytest.mark.codex_bin), "app-server"])
async def test_live_native_start_and_precise_resume(tmp_path, monkeypatch, first_transport):
    if first_transport == "exec" and not await asyncio.to_thread(codex_cli_works):
        pytest.skip(live_reason("history-seeder", "The independent exec history seeder requires a usable PATH Codex"))
    database = Database(str(tmp_path / "product.db"))
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    agent = await database.get_system_agent()
    await database.update_agent(agent["id"], mcp_servers=[])
    manager = SessionManager()
    await manager.initialize(database)
    session = await manager.create_session(agent["id"], "Live native input", str(tmp_path), backend="codex")
    events = []
    metrics = MetricsStore(str(tmp_path / "native-metrics.db"))
    await metrics.initialize()
    monkeypatch.setattr(monitor, "monitor", metrics)

    async def observe(event):
        events.append(event)

    async def submit(text, identity, attachments):
        reply = await submit_client_message(manager, session.id, text, attachments, identity, wiki_mode=None)
        async with asyncio.timeout(120):
            while (snapshot := manager.dispatch_snapshot(session.id))["active_request_id"] is not None or snapshot["items"]:
                await asyncio.sleep(.05)
        status = await submission_status(manager, session.id, identity)
        assert status["outcome"]["status"] == "success", status
        return await database.read_session_result(session.id, reply["request_id"]), status

    manager.on_broadcast("live-native", observe)
    try:
        phrase = f"amber-{uuid.uuid4().hex}"
        seeded = None
        if first_transport == "exec":
            seeded = await seed_exec_history(manager, database, session,
                f"Remember {phrase} for my next message. Reply only OK. Do not use tools or helpers.")
        # The exec-origin phrase must be learned from the old history alone.
        remember = "" if seeded is not None else f" Remember the phrase {phrase} for my next message."
        attachment = save_upload(session.id, "input.txt", b"NATIVE_ATTACHMENT_47", user_id=session.user_id)
        result, first = await submit(
            "Use the command tool to read the attached input.txt and copy its exact bytes to artifact.txt "
            f"in the working directory. Reply with its text.{remember} Do not spawn helpers.", "first", [attachment.id],
        )
        native_id = session.claude_session_id
        assert native_id
        if seeded is not None:
            assert native_id == seeded
        assert "NATIVE_ATTACHMENT_47" in "".join(result.fragments)
        assert (tmp_path / "artifact.txt").read_bytes() == b"NATIVE_ATTACHMENT_47"
        assert any(event.get("type") == "tool_result" for event in events)
        result, second = await submit("Reply only with the phrase I asked you to remember. Do not use helpers.", "second", [])
        assert phrase in "".join(result.fragments)
        evidence = second["execution"]["native_inputs"][0]
        assert evidence["state"] == "accepted" and evidence["thread_id"] == native_id
        assert first["execution"]["native_inputs"][0]["turn_id"] != evidence["turn_id"]
        assert second["outcome"]["recovery"] == {"transient": 0, "idle": 0, "stale_session": 0, "premature_exit": 0}
        await metrics.drain()
        response_rows = await query.codex_turns(metrics.conn)
        measured_requests = {row["request_id"] for row in response_rows if row["responses"] > 0 and row["output_tokens"] > 0}
        assert second["request_id"] in measured_requests, response_rows
        assert first["request_id"] in measured_requests, response_rows
        runs = await query.codex_runs(metrics.conn)
        assert all(run["resource_state"] == "proven" and run["metrics_unavailable"] == 0 for run in runs), runs
    finally:
        await manager.interrupt(session.id)
        await manager.await_session_execution(session.id, timeout=10)
        await manager.close_session_owners()
        await metrics.stop()
        await database.close()


@pytest.mark.parametrize("first_transport", [pytest.param("exec", marks=pytest.mark.codex_bin), "app-server"])
async def test_live_old_and_native_history_fork_continue_independently(tmp_path, first_transport):
    if first_transport == "exec" and not await asyncio.to_thread(codex_cli_works):
        pytest.skip(live_reason("history-seeder", "The independent exec history seeder requires a usable PATH Codex"))
    database = Database(str(tmp_path / "fork-product.db"))
    await database.initialize()
    await create_account(database, extra_roots=[tmp_path])
    agent = await database.get_system_agent()
    await database.update_agent(agent["id"], mcp_servers=[])
    manager = SessionManager()
    await manager.initialize(database)
    work = tmp_path / "work"
    work.mkdir()
    parent = await manager.create_session(agent["id"], "Live fork source", str(work), backend="codex")

    async def ask(session, prompt):
        started = asyncio.get_running_loop().time()
        events = deque(maxlen=16)

        async def observe(event):
            if event.get("session_id") == session.id:
                events.append((round(asyncio.get_running_loop().time() - started, 3),
                               event.get("type"), event.get("request_id")))

        manager.on_broadcast("live-fork-request", observe)
        try:
            receipt = await manager.start_message(session.id, prompt)
            try:
                completion = await asyncio.wait_for(receipt.wait(), 120)
            except TimeoutError as error:
                dispatch = manager.dispatch_snapshot(session.id)
                execution = receipt.execution
                raise AssertionError(
                    f"Fork request {receipt.request_id} ({receipt.disposition}) waited for completion. "
                    f"active={dispatch['active_request_id']}, queued="
                    f"{[item['request_id'] for item in dispatch['items']]}, "
                    f"driver={execution.driver_state if execution else None}, "
                    f"attempts={[(attempt.attempt_id, attempt.state) for attempt in execution.attempts] if execution else []}, "
                    f"events=(seconds, type, request_id) {list(events)}"
                ) from error
            assert completion.outcome.status == "success", completion
            await manager.await_session_execution(session.id, timeout=10)
            return await database.read_session_result(session.id, receipt.request_id)
        finally:
            manager.remove_broadcast("live-fork-request")

    try:
        phrase = f"amber-{uuid.uuid4().hex}"
        seeded = None
        if first_transport == "exec":
            seeded = await seed_exec_history(manager, database, parent,
                f"Remember {phrase} in this conversation. Reply only OK. Do not use tools or helpers.")
        remember = "" if seeded is not None else f" Remember {phrase} in this conversation."
        first = await ask(parent, "Use the command tool to write FORK_ARTIFACT_81 into seed.txt in the working directory. "
                          f"{remember} Reply with the phrase I asked you to remember. Do not spawn helpers.")
        assert phrase in first.reply_text()
        if seeded is not None:
            assert parent.claude_session_id == seeded
        assert (work / "seed.txt").read_text().strip() == "FORK_ARTIFACT_81"
        branch = await manager.duplicate_session(parent.id, user_id=parent.user_id)
        assert branch.claude_session_id and branch.claude_session_id != parent.claude_session_id
        assert branch.user_id == parent.user_id and branch.backend == "codex"
        from pathlib import Path

        assert (Path(branch.working_dir) / "seed.txt").read_bytes() == (work / "seed.txt").read_bytes()
        assert (await database.read_session_result(branch.id, first.request_id)).fragments == first.fragments
        fork_reply = await ask(branch, "Use the command tool to write BRANCH_ONLY into branch-only.txt in the current working "
                               "directory. Reply with the phrase I asked you to remember. Do not spawn helpers.")
        assert phrase in fork_reply.reply_text()
        assert (Path(branch.working_dir) / "branch-only.txt").read_text().strip() == "BRANCH_ONLY"
        assert not (work / "branch-only.txt").exists()
        source_reply = await ask(parent, "Reply only with the phrase I asked you to remember. Do not use helpers.")
        assert phrase in source_reply.reply_text()
        await manager.delete_session(parent.id)
        assert (await database.read_session_result(branch.id, first.request_id)).fragments == first.fragments
    finally:
        await manager.drain_turns(timeout=10)
        await manager.close_session_owners()
        await database.close()
