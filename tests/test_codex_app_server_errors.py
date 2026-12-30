"""Native diagnostics, quota and input uncertainty retain their own boundaries."""

import asyncio
import json
from dataclasses import replace

import pytest

from server.config import settings
from server.harness import get_harness
from tests import native_app_server as native_tests
from tests.native_app_server import (
    ROOT,
    arm_idle_timeout,
    child_end,
    child_start,
    inject,
    item,
    terminal,
    until,
)
from tests.test_session_manager import _bind_credential

native_runtime = native_tests.native_runtime


def failed(info, message="Provider refused the request"):
    frame = terminal("failed")
    frame["params"]["turn"]["error"] = {"message": message, "codexErrorInfo": info}
    return frame


@pytest.mark.parametrize("error", [
    {"message": "connection reset"},
    {"message": "401 Unauthorized", "codexErrorInfo": "unauthorized"},
])
async def test_interrupted_root_cannot_retry_or_reject_login(native_runtime, tmp_path, monkeypatch, error):
    manager, database, session, mode, starts, events = native_runtime
    monkeypatch.setattr(manager, "_TRANSIENT_RETRY_BASE_DELAY", .001)
    credential = await _bind_credential(manager, "codex")
    await manager.update_session_configuration(session.id, {
        "expected_backend": session.backend, "expected_configuration_version": session.configuration_version,
        "credential_id": credential,
    }, session.user_id)
    mode[0] = "control_output"
    receipt = await manager.start_message(session.id, "Keep the interrupted request")
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    mode[0] = "normal"
    frame = terminal("interrupted")
    frame["params"]["turn"]["error"] = error
    inject(tmp_path, frame)
    await asyncio.wait_for(receipt.wait(), 4)
    saved = await database.read_session_result(session.id, receipt.request_id)
    submission = await database.get_submission_for_request(session.id, receipt.request_id)
    assert len(starts) == 1
    assert [entry["state"] for entry in submission["native_inputs"]] == ["accepted"]
    assert saved.outcome.status == saved.outcome.native_status == "interrupted"
    assert error["message"] in saved.outcome.message
    assert saved.outcome.code not in {"auth_failed", "auth_expired"}
    assert not any(saved.outcome.recovery.values())
    assert not (await database.get_credential(credential))["needs_reconnect"]
    assert not any(event.get("code") in {"auth_failed", "auth_expired"} for event in events)


@pytest.mark.parametrize("status", ["interrupted", "failed"])
async def test_only_failed_root_can_classify_auth_diagnostic(native_runtime, tmp_path, monkeypatch, status):
    # Enable a controlled text match to exercise the shared Owner policy.
    # Real Codex authentication rejections require typed provider evidence.
    harness = get_harness("codex")
    monkeypatch.setattr(harness, "profile", replace(harness.profile, auth_error_patterns=("login expired",)))
    manager, _, session, mode, starts, _ = native_runtime
    mode[0] = "control_output"
    receipt = await manager.start_message(session.id, "Check the authenticated session")
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    frame = terminal(status)
    frame["params"]["turn"]["error"] = {"message": "Login expired"}
    inject(tmp_path, frame)
    outcome = (await asyncio.wait_for(receipt.wait(), 4)).outcome
    assert outcome.status == status
    assert outcome.code == ("auth_failed" if status == "failed" else None)
    assert len(starts) == 1 and not any(outcome.recovery.values())


async def test_unrelated_401_in_failed_root_does_not_revoke_credential(native_runtime, tmp_path):
    manager, database, session, mode, starts, events = native_runtime
    credential = await _bind_credential(manager, "codex")
    await manager.update_session_configuration(session.id, {"expected_backend": session.backend, "expected_configuration_version": session.configuration_version, "credential_id": credential}, session.user_id)
    mode[0] = "control_output"
    receipt = await manager.start_message(session.id, "Use the connector")
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    inject(tmp_path, failed("other", "Connector error 401 Unauthorized"))
    completion = await asyncio.wait_for(receipt.wait(), 4)
    assert completion.outcome.status == "failed"
    assert not (await database.get_credential(credential))["needs_reconnect"]
    assert not any(event.get("code") == "auth_expired" for event in events)
    assert len(starts) == 1


@pytest.mark.parametrize("info", ["unauthorized", {"httpConnectionFailed": {"httpStatusCode": 401}},
                                  {"responseStreamConnectionFailed": {"httpStatusCode": 401}}])
async def test_provider_auth_without_adoption_proof_preserves_current_login(native_runtime, tmp_path, info):
    manager, database, session, mode, starts, events = native_runtime
    credential = await _bind_credential(manager, "codex")
    await manager.update_session_configuration(session.id, {"expected_backend": session.backend, "expected_configuration_version": session.configuration_version, "credential_id": credential}, session.user_id)
    mode[0] = "control_output"
    receipt = await manager.start_message(session.id, "Original request")
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    inject(tmp_path, failed(info))
    completion = await asyncio.wait_for(receipt.wait(), 4)
    assert completion.outcome.code == "auth_failed"
    assert not (await database.get_credential(credential))["needs_reconnect"]
    assert len([event for event in events if event.get("code") == "auth_failed"]) == 1
    assert len(starts) == 1 and not any(completion.outcome.recovery.values())


async def test_reader_traceback_and_observer_cleanup_stay_in_protected_logs(
    native_runtime, tmp_path, monkeypatch, caplog,
):
    from server.harness.codex_app_server import AppServerDriver

    manager, database, session, mode, starts, events = native_runtime
    mode[0] = "control_output"
    receipt = await manager.start_message(session.id, "Reader failure")
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    marker = starts[0].mcp_servers[0].credential
    close = AppServerDriver.close_observations

    def refused(*args, **kwargs):
        raise ValueError(f"Reader refused {marker}") from RuntimeError(f"Reader cause {marker}")

    async def cleanup(driver, **kwargs):
        await close(driver, **kwargs)
        raise ValueError(f"Observer cleanup failed {marker}") from RuntimeError(f"Cleanup cause {marker}")

    monkeypatch.setattr(AppServerDriver, "receive_frame", refused)
    monkeypatch.setattr(AppServerDriver, "close_observations", cleanup)
    inject(tmp_path, terminal())
    completion = await asyncio.wait_for(receipt.wait(), 5)
    assert completion.outcome.status == "failed"
    assert "Reader cause" in caplog.text and "Cleanup cause" in caplog.text
    assert "Traceback" in caplog.text and marker not in caplog.text
    for copy in (str(events), (await database.read_message_export(session.id, session.user_id)).model_dump_json()):
        assert "Reader refused" in copy and marker not in copy
        assert "Traceback" not in copy and "Reader cause" not in copy


@pytest.mark.parametrize("phase", ["resume", "retry", "reader"])
async def test_failure_uses_original_run_before_and_after_attempt_start(native_runtime, tmp_path, monkeypatch, caplog, phase):
    from server.harness.codex_app_server import AppServerDriver
    from server.harness.run import HarnessRun
    from server.mcp_identity import McpInputBinding

    manager, database, session, mode, starts, events = native_runtime
    marker = "synthetic-input-challenge"
    failure = RuntimeError(f"Original {phase} refused {marker}")
    cause = ValueError(f"Input unavailable {marker}")
    mode[0] = "control_output"
    if phase == "retry":
        monkeypatch.setattr(manager, "_TRANSIENT_RETRY_BASE_DELAY", .001)
        receipt = await manager.start_message(session.id, "Retry after transient failure")
        await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    if phase != "reader":
        monkeypatch.setattr(AppServerDriver, "mcp_input_binding", McpInputBinding("test", marker))

        async def refuse(*args, **kwargs):
            raise failure from cause

        monkeypatch.setattr(database, "read_resume_facts", refuse)
    else:
        read = HarnessRun.stream

        async def broken(run):
            yield await anext(read(run))
            run.redact_mcp_input_challenge(marker)
            raise failure from cause

        monkeypatch.setattr(HarnessRun, "stream", broken)
    if phase == "retry":
        inject(tmp_path, failed("serverOverloaded"))
    else:
        receipt = await manager.start_message(session.id, "Show the failure")
    completion = await asyncio.wait_for(receipt.wait(), 5)
    assert completion.outcome.status == "failed" and completion.outcome.code == "backend_exception"
    assert completion.outcome.message == f"Original {phase} refused [redacted]"
    assert failure.__cause__ is cause and marker in str(failure)
    assert "Input unavailable" in caplog.text and "RuntimeError" in caplog.text
    assert marker not in caplog.text and marker not in str(events)
    assert marker not in (await database.read_message_export(session.id, session.user_id)).model_dump_json()


async def test_stop_during_resume_keeps_original_preparation_diagnostic(native_runtime, monkeypatch, caplog):
    from server.harness.codex_app_server import AppServerDriver
    from server.mcp_identity import McpInputBinding

    manager, database, session, _, starts, events = native_runtime
    marker = "synthetic-late-challenge"
    monkeypatch.setattr(AppServerDriver, "mcp_input_binding", McpInputBinding("test", marker))
    entered, release = asyncio.Event(), asyncio.Event()

    async def refuse(*args, **kwargs):
        entered.set()
        await release.wait()
        raise RuntimeError(f"Late preparation {marker}") from ValueError(f"Resume cause {marker}")

    monkeypatch.setattr(database, "read_resume_facts", refuse)
    receipt = await manager.start_message(session.id, "Stop while preparing")
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await asyncio.wait_for(manager.interrupt(session.id), 3)
    finally:
        release.set()
    completion = await asyncio.wait_for(receipt.wait(), 4)
    await manager.drain_turns()
    assert completion.outcome.status == "interrupted" and not starts
    assert len([frame for frame in events if frame.get("terminal")]) == 1
    assert len([row for row in await database.load_messages(session.id) if row["type"] == "result"]) == 1
    assert caplog.text.count("RuntimeError: Late preparation [redacted]") == 1
    assert caplog.text.count("ValueError: Resume cause [redacted]") == 1
    assert marker not in caplog.text and "Late preparation" not in str(events)


async def test_protocol_failure_protects_values_before_json_encoding(native_runtime, tmp_path, monkeypatch, caplog):
    manager, database, session, mode, starts, events = native_runtime
    marker = 'fixture"route\\hidden-end'
    monkeypatch.setattr("server.mcp_identity.mint", lambda *args, **kwargs: marker)
    mode[0] = "control_output"
    receipt = await manager.start_message(session.id, "Keep protocol context")
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    assert any(entry.credential == marker for entry in starts[0].mcp_servers)
    inject(tmp_path, {"id": 43, "method": "unsupported/request", "params": {
        "threadId": ROOT, "detail": marker, "region": "visible-east"}})
    completion = await asyncio.wait_for(receipt.wait(), 5)
    assert completion.outcome.status == "failed"
    page = await database.read_message_export(session.id, session.user_id)
    for copy in (str(events), page.model_dump_json(), str(completion.outcome), caplog.text):
        assert "hidden-end" not in copy
    assert "visible-east" in str(events) and "visible-east" in page.model_dump_json()


@pytest.mark.parametrize("last_status", ["completed", "failed"])
async def test_native_errors_are_masked_before_recovery_and_export(
    native_runtime, tmp_path, monkeypatch, caplog, last_status,
):
    manager, database, session, mode, starts, events = native_runtime
    marker = "synthetic-route-value"
    monkeypatch.setattr("server.mcp_identity.mint", lambda *args, **kwargs: marker)
    mode[0] = "control_output"
    receipt = await manager.start_message(session.id, "Keep details")
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    assert any(entry.credential == marker for entry in starts[0].mcp_servers)
    detail = json.dumps({"status": "Bearer '", "Cookie": "name='hidden-cookie",
                         "detail": 'Authorization: Basic\t"hidden-auth" visible suffix', "region": "visible-west"})
    retry = {"method": "error", "params": {"threadId": ROOT, "turnId": "turn-1", "willRetry": True,
        "error": {"message": f"Retry detail {marker} {detail}", "codexErrorInfo": "other",
                  "extra": [{"password": "hidden-password", "region": "east", "reason": f"Denied {marker}",
                             "detail": detail, "headers": [["Authorization", "Basic hidden-header"], ["Region", "east"]]}]}}}
    final = terminal() if last_status == "completed" else failed("other", f"Provider refused {marker}")
    inject(tmp_path, retry, item(ROOT, "turn-1", "final", "Root answer"), final)
    completion = await asyncio.wait_for(receipt.wait(), 4)
    assert completion.outcome.status == ("success" if last_status == "completed" else "failed")
    if last_status == "failed":
        assert "Provider refused" in completion.outcome.message
    messages = await database.load_messages(session.id)
    page = await database.read_message_export(session.id, session.user_id)
    for copy in (events, messages, page.model_dump_json(), completion.outcome, caplog.text):
        assert marker not in str(copy) and "hidden-password" not in str(copy)
        assert "hidden-header" not in str(copy)
        assert "hidden-auth" not in str(copy) and "hidden-cookie" not in str(copy)
    assert all("visible-west" in str(copy) for copy in (events, messages, page.model_dump_json()))
    assert any("Retry detail" in frame.get("message", "") for frame in events if frame.get("type") == "recovery")
    row = next(row for row in messages if row["type"] == "recovery" and "Retry detail" in row["content"]["message"])
    provider = row["tool_input"]["provider_error"]
    assert provider["willRetry"] and provider["extra"][0]["region"] == "east"
    assert provider["extra"][0]["reason"] == "Denied [redacted]"
    assert json.loads(provider["extra"][0]["detail"])["detail"].endswith(" visible suffix")
    assert provider["extra"][0]["headers"] == [["Authorization", "[redacted]"], ["Region", "east"]]


@pytest.mark.parametrize("last_status", ["completed", "failed"])
async def test_native_retry_and_child_errors_are_diagnostics_even_if_root_later_fails(native_runtime, tmp_path, last_status):
    manager, database, session, mode, starts, events = native_runtime
    mode[0] = "control_output"
    receipt = await manager.start_message(session.id, "Keep the original attempt")
    await until(lambda: session._run.backend is not None and session._run.backend.active_turn is not None)
    retry = {"method": "error", "params": {"threadId": ROOT, "turnId": "turn-1", "willRetry": True,
        "error": {"message": "Temporary auth rejection", "codexErrorInfo": "unauthorized"}}}
    child_error = {"method": "error", "params": {"threadId": "child", "turnId": "child-turn", "willRetry": False,
        "error": {"message": "Child error 401 Unauthorized", "codexErrorInfo": "unauthorized"}}}
    inject(tmp_path, retry, child_start(), child_error, item(ROOT, "turn-1", "final", "Root answer"),
           terminal() if last_status == "completed" else failed("other", "Unclassified provider refusal"))
    completion = await asyncio.wait_for(receipt.wait(), 4)
    assert completion.outcome.status == ("success" if last_status == "completed" else "failed")
    assert completion.outcome.code != "auth_expired"
    assert len(starts) == 1 and not any(completion.outcome.recovery.values())
    diagnostics = [row for row in await database.load_messages(session.id)
                   if row["type"] == "recovery" and row["tool_input"].get("provider_error")]
    assert len(diagnostics) >= 2
    retry_row = next(row for row in diagnostics if row["tool_input"]["provider_error"].get("willRetry"))
    child_row = next(row for row in diagnostics if row["content"]["message"] == "Child error 401 Unauthorized")
    assert retry_row["runtime_metadata"]["native"]["turn_id"] == "turn-1"
    assert child_row["runtime_metadata"]["native"]["thread_id"] == "child"
    assert retry_row["runtime_metadata"]["request_id"] == receipt.request_id


@pytest.mark.parametrize("budget", [0, 2])
async def test_native_idle_continuation_uses_the_configured_logical_budget(native_runtime, tmp_path, monkeypatch, budget):
    manager, database, session, mode, starts, _ = native_runtime
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", .5)
    monkeypatch.setattr(settings, "turn_idle_max_retries", budget)
    mode[0] = "control_output"
    receipt = await manager.start_message(session.id, "One execution")

    async def accepted():
        saved = await database.get_submission_for_request(session.id, receipt.request_id)
        return bool(saved and saved["native_inputs"] and saved["native_inputs"][0]["state"] == "accepted")

    await native_tests.wait_until(accepted)
    assert session._run.backend.active_turn is not None
    inject(tmp_path, item(ROOT, "turn-1", "progress", "Accepted before idle"))
    completion = await asyncio.wait_for(receipt.wait(), 5)
    assert completion.outcome.status == "failed" and completion.outcome.code == "turn_timeout"
    assert completion.outcome.watchdog.native_cancel_observed
    assert completion.outcome.watchdog.retirement == "proven"
    assert len(starts) == 1 + budget and completion.outcome.recovery["idle"] == budget
    assert len((tmp_path / "native-business.jsonl").read_text().splitlines()) == 1 + budget
    assert await receipt.execution.wait_resources() == ("proven",) * (1 + budget)


@pytest.mark.parametrize("interrupt_reply", ["rejected", "unacknowledged"])
async def test_root_interrupt_without_cancel_ack_does_not_prove_cancellation(
    interrupt_reply, native_runtime, monkeypatch,
):
    manager, database, session, mode, starts, _ = native_runtime
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    monkeypatch.setattr(settings, "turn_idle_max_retries", 0)
    mode[0] = f"control_interrupt_{interrupt_reply}"
    receipt = await manager.start_message(session.id, "Run until the original idle limit")
    # Expire the idle budget only once the peer has a root to interrupt.
    owner = manager._session_owners[id(session)]
    await until(lambda: owner.runtime.current is not None and owner.runtime.current.start_ended)
    attempt = owner.runtime.current.attempt
    assert attempt.backend.active_turn is not None
    clock = attempt.clock
    clock.baseline -= clock.policy.hard
    owner.wake()
    completion = await asyncio.wait_for(receipt.wait(), 5)
    assert completion.outcome.code == "turn_timeout"
    saved = await database.read_session_result(session.id, receipt.request_id)
    watchdog = saved.outcome.watchdog
    assert saved.outcome.native_status == "interrupted"
    assert watchdog.cancel_requested and watchdog.retirement == "proven"
    assert watchdog.native_cancel_observed is False
    assert "The backend reported cancellation." not in saved.outcome.message
    assert len(starts) == 1


@pytest.mark.parametrize("noise", ["root_nonretry", "child_error", "child_terminal", "ended_child_retry"])
async def test_repeated_native_errors_cannot_extend_idle_budget(native_runtime, tmp_path, monkeypatch, noise):
    manager, database, session, mode, starts, _ = native_runtime
    mode[0] = "control_output"
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 10)
    monkeypatch.setattr(settings, "turn_idle_max_retries", 0)
    monkeypatch.setattr(settings, "turn_max_seconds", 3)
    receipt = await manager.start_message(session.id, "Keep the original idle deadline")
    await arm_idle_timeout(native_runtime, .5)
    inject(tmp_path, child_start())
    if noise == "ended_child_retry":
        inject(tmp_path, child_end())
    error = {"message": "Still retrying without progress", "codexErrorInfo": "serverOverloaded"}
    if noise == "child_terminal":
        repeated = child_end()
        repeated["params"]["turn"]["status"] = "failed"
        repeated["params"]["turn"]["error"] = error
    else:
        repeated = {"method": "error", "params": {"error": error, "willRetry": noise == "ended_child_retry",
            "threadId": ROOT if noise == "root_nonretry" else "child",
            "turnId": "turn-1" if noise == "root_nonretry" else "child-turn"}}
    for _ in range(18):
        inject(tmp_path, repeated)
        await asyncio.sleep(.04)
    assert not session._run.backend or not session._run.backend.question_admission_open
    completion = await asyncio.wait_for(receipt.wait(), 3)
    assert completion.outcome.status == "failed" and completion.outcome.code == "turn_timeout"
    assert not any(completion.outcome.recovery.values())
    assert len(starts) == 1
    assert len((tmp_path / "native-business.jsonl").read_text().splitlines()) == 1
    assert any(row["type"] == "recovery" and (row["tool_input"] or {}).get("provider_error")
               for row in await database.load_messages(session.id))


@pytest.mark.parametrize("info,code", [("usageLimitExceeded", "usage_limit_exceeded"),
                                     ("rateLimitExceeded", "rate_limit_exceeded")])
async def test_quota_and_unqualified_rate_limit_keep_one_attempt(native_runtime, tmp_path, monkeypatch, info, code):
    manager, database, session, mode, starts, events = native_runtime
    # This test exercises a provider failure after acceptance. Allow the real
    # acceptance write to finish under xdist load before sending the failure.
    monkeypatch.setattr("server.harness.codex_rpc.RPC_TIMEOUT", 3)
    mode[0] = "control_output"
    receipt = await manager.start_message(session.id, "One request")

    async def accepted():
        saved = await database.get_submission_for_request(session.id, receipt.request_id)
        return bool(saved and saved["native_inputs"] and saved["native_inputs"][0]["state"] == "accepted")

    await native_tests.wait_until(accepted)
    inject(tmp_path, {"__stderr": "Connector error 401 Unauthorized"}, failed(info))
    completion = await asyncio.wait_for(receipt.wait(), 4)
    assert completion.outcome.status == "failed" and not any(completion.outcome.recovery.values())
    assert completion.outcome.provider_code == code
    assert not any(event.get("code") == "auth_expired" for event in events)
    diagnostics = [row for row in await database.load_messages(session.id) if row["type"] == "recovery"]
    assert diagnostics[0]["content"]["code"] == code
    assert len(starts) == 1


async def test_generic_start_rpc_error_preserves_unknown_input(native_runtime, tmp_path):
    manager, database, session, mode, starts, _ = native_runtime
    mode[0] = "start_internal_error"
    receipt = await manager.start_message(session.id, "An uncertain effect")
    completion = await asyncio.wait_for(receipt.wait(), 4)
    saved = await database.get_submission_for_request(session.id, receipt.request_id)
    assert saved["native_inputs"][0]["state"] == "unknown"
    assert completion.outcome.status == "failed" and len(starts) == 1
    assert len((tmp_path / "native-business.jsonl").read_text().splitlines()) == 1


async def test_malformed_retries_before_ack_cannot_crowd_out_valid_output(native_runtime, tmp_path, monkeypatch):
    monkeypatch.setattr("server.harness.codex_rpc.RPC_TIMEOUT", 5)
    manager, database, session, mode, starts, _ = native_runtime
    mode[0] = "control_delayed_ack"
    receipt = await manager.start_message(session.id, "Keep the original turn")
    await until(lambda: (tmp_path / "native-business.jsonl").exists())
    request, = [frame for frame in native_tests.wire_frames(tmp_path) if frame.get("method") == "turn/start"]
    source = {"threadId": ROOT, "turnId": "turn-1", "willRetry": True}
    malformed = {"method": "error", "params": {**source, "error": {}}}
    valid = {"method": "error", "params": {**source, "error": {"message": "Recovering response stream"}}}
    inject(tmp_path, *([malformed] * 257), valid, {"id": request["id"], "result": {"turn": {"id": "turn-1"}}},
           item(ROOT, "turn-1", "final", "Recovered in this turn"), terminal())
    completion = await asyncio.wait_for(receipt.wait(), 6)
    assert completion.outcome.status == "success" and completion.outcome.recording_integrity == "complete"
    assert len(starts) == 1 and not any(completion.outcome.recovery.values())
    saved = await database.read_session_result(session.id, receipt.request_id)
    assert saved.fragments == ("Recovered in this turn",)
    submission = await database.get_submission_for_request(session.id, receipt.request_id)
    assert submission["native_inputs"][0]["acceptance_source"] == "start_response"
    retry, = [row for row in await database.load_messages(session.id) if row["type"] == "recovery"]
    assert retry["runtime_metadata"]["native"]["turn_id"] == "turn-1"
    assert retry["runtime_metadata"]["request_id"] == receipt.request_id
    assert "Recovering response stream" in retry["content"]["message"]


async def test_retry_notification_before_ack_is_bound_and_retained_without_becoming_failure(native_runtime, tmp_path):
    manager, database, session, mode, starts, events = native_runtime
    mode[0] = "stop_late_accepted"
    receipt = await manager.start_message(session.id, "One original root")
    await until(lambda: (tmp_path / "native-business.jsonl").exists())
    inject(tmp_path, {"method": "error", "params": {"threadId": ROOT, "turnId": "turn-1", "willRetry": True,
               "error": {"message": "Recovering response stream", "codexErrorInfo": "serverOverloaded"}}},
           {"method": "item/completed", "params": {"threadId": ROOT, "turnId": "turn-1",
               "item": {"type": "userMessage", "id": "original", "content": [], "clientId": receipt.request_id}}},
           item(ROOT, "turn-1", "final", "Recovered in this turn"), terminal())
    completion = await asyncio.wait_for(receipt.wait(), 4)
    assert completion.outcome.status == "success" and not any(completion.outcome.recovery.values())
    diagnostics = [row for row in await database.load_messages(session.id) if row["type"] == "recovery"]
    assert diagnostics[0]["runtime_metadata"]["native"]["turn_id"] == "turn-1"
    assert diagnostics[0]["tool_input"]["provider_error"]["willRetry"] is True
    assert (await database.get_submission_for_request(session.id, receipt.request_id))["native_inputs"][0]["state"] == "accepted"
    assert len(starts) == 1


async def test_codex_keeps_escaped_surrogates_readable_through_terminal(native_runtime, tmp_path):
    from server.routers.sessions import get_session

    manager, database, session, mode, _, events = native_runtime
    mode[0] = "control_delayed_ack"
    receipt = await manager.start_message(session.id, "Save all text")
    await until(lambda: (tmp_path / "native-business.jsonl").exists())
    start, = [frame for frame in native_tests.wire_frames(tmp_path) if frame.get("method") == "turn/start"]
    inject(tmp_path, {"id": "other", "result": []}, item(ROOT, "turn-1", "final", "中\ud800🙂\udfff尾"),
           {"id": start["id"], "result": {"turn": {"id": "turn-1"}}}, terminal())
    assert (await asyncio.wait_for(receipt.wait(), 4)).outcome.status == "success"
    saved = await database.read_session_result(session.id, receipt.request_id)
    assert saved.reply_text() == "中�🙂�尾"
    assert any(row.get("content") == "中�🙂�尾" for row in events)
    detail = await get_session(manager, session.id, user_id=session.user_id, view="browser")
    assert any(row.content == "中�🙂�尾" for row in detail.messages)
