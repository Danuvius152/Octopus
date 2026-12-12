"""Claude failures through the original request, browser socket and saved history."""

import asyncio
import sys
from dataclasses import replace

import pytest

from server.config import settings
from server.harness import HarnessRun, get_harness
from server.users import UserManager
from tests.claude_runtime import SID, inject, inputs
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.native_app_server import until
from tests.test_session_manager import _bind_credential
from tests.test_session_manager import manager as manager
from tests.websocket_client import connection, receipt_frame


async def failed_turn(claude_runtime, tmp_path, payload):
    manager, db, session, _, _ = claude_runtime
    (tmp_path / "claude-plan.json").write_text('{"hold": true}')
    bearer = await UserManager(db).issue_token(session.user_id)
    async with connection(manager, bearer) as browser:
        receipt = await manager.start_message(session.id, "Explain the failure")
        current = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
        if "type" not in payload:
            payload = {"type": "result", "subtype": "error_during_execution", "is_error": True, **payload}
        inject(tmp_path, {"session_id": SID, "user_message_uuid": current, **payload})
        completion = await asyncio.wait_for(receipt.wait(), 4)
        terminal = await receipt_frame(browser[1], "result")
    saved, = [row for row in await db.load_messages(session.id) if row["type"] == "result"]
    assert completion.recording_state == "committed"
    assert completion.input_request_id == completion.request_id == terminal["request_id"] == receipt.request_id
    assert terminal["session_id"] == session.id
    assert saved["tool_input"]["attempt_context"] == {
        "request_id": receipt.request_id, "attempt_id": terminal["attempt_id"],
    }
    assert terminal["terminal"] and terminal["is_error"] and saved["is_error"]
    outcome = completion.outcome
    assert outcome.request_id == receipt.request_id and outcome.status == "failed"
    assert terminal["message"] == outcome.message
    for content in (terminal["content"], saved["content"]):
        assert content["request_id"] == receipt.request_id
        assert content["status"] == "failed"
        assert content["message"] == outcome.message
    return outcome


async def test_current_failure_reports_readable_errors_in_order(claude_runtime, tmp_path):
    outcome = await failed_turn(claude_runtime, tmp_path, {
        "errors": ["  First cause ", None, 42, " ", {"text": "malformed"}, "Second cause"],
        "result": "Unused fallback",
    })
    assert outcome.message == "First cause\nSecond cause"


@pytest.mark.parametrize(("payload", "expected"), [
    ({"errors": ["\x00 ", {}, 9, None], "result": " Invalid region\x07 "}, "Invalid region"),
    ({"errors": "wrong shape", "result": "No capacity"}, "No capacity"),
    ({"errors": ["broken\ud800"], "result": "Valid cause"}, "Valid cause"),
    ({"errors": [None, "  "], "result": {"message": "wrong shape"}}, "The backend reported a failed terminal result."),
])
async def test_current_failure_fallback(claude_runtime, tmp_path, payload, expected):
    outcome = await failed_turn(claude_runtime, tmp_path, payload)
    assert outcome.message == expected


async def bind_credential(claude_runtime, secret):
    manager, _, session, _, _ = claude_runtime
    credential = await _bind_credential(manager, "claude-code", secret=secret)
    await manager.update_session_configuration(session.id, {
        "expected_backend": session.backend, "expected_configuration_version": session.configuration_version,
        "credential_id": credential,
    }, session.user_id)
    return credential


async def test_masks_original_values_before_cleaning_and_limiting(claude_runtime, tmp_path, monkeypatch):
    secret = "provider-literal-without-key-prefix"
    await bind_credential(claude_runtime, secret)
    monkeypatch.setattr(settings, "auth_token", "runtime-literal-with-trailing-space ")
    outcome = await failed_turn(claude_runtime, tmp_path, {
        "errors": [f"Region\x07 denied {settings.auth_token}", "\x00", f"Check {secret}",
                   "Bearer test-account-token and sk-test-account-key", "x" * 1910 + secret + "tail-marker"],
    })
    prefix = "Region denied [redacted]\nCheck [redacted]\nBearer [redacted] and [redacted]\n"
    assert outcome.message == prefix + "x" * 1910 + "[redacted]tail-…"


async def test_cleaned_and_joined_diagnostics_mask_secrets_before_truncation(claude_runtime, tmp_path, monkeypatch):
    await bind_credential(claude_runtime, "joined-provider\nvalue-over-the-limit")
    monkeypatch.setattr(settings, "auth_token", "service-credential")
    outcome = await failed_turn(claude_runtime, tmp_path, {
        "errors": ["Denied service-\x01credential", "x" * 1960 + "joined-provider", "value-over-the-limit", "end"],
    })
    assert outcome.message == "Denied [redacted]\n" + "x" * 1960 + "[redacted]\nend"


async def test_stale_history_keeps_raw_classification_private(claude_runtime, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "auth_token", "unpatterned-current-token")
    outcome = await failed_turn(claude_runtime, tmp_path, {
        "errors": [f"Cannot open history for {settings.auth_token}"],
        "result": f"No conversation found with session ID: {SID}",
    })
    assert outcome.code == "recovery_unproven"
    assert not any(outcome.recovery.values())
    assert outcome.message.endswith("\nCannot open history for [redacted]")
    assert outcome.message.count("Cannot open history") == 1
    assert settings.auth_token not in outcome.message
    assert "No conversation found" not in outcome.message


async def test_settlement_rechecks_the_join_with_recovery_guidance(claude_runtime, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "auth_token", "before continuing.\nPrivate detail")
    outcome = await failed_turn(claude_runtime, tmp_path, {
        "errors": ["Private detail for unavailable history"],
        "result": f"No conversation found with session ID: {SID}",
    })
    assert outcome.code == "recovery_unproven"
    assert outcome.message.endswith("[redacted] for unavailable history")
    assert settings.auth_token not in outcome.message


@pytest.mark.parametrize("rejected", [False, True], ids=["display-only", "raw-rejection"])
async def test_only_raw_rejection_invalidates_credential(claude_runtime, tmp_path, rejected):
    _, db, _, _, _ = claude_runtime
    credential = await bind_credential(claude_runtime, "literal-provider-value")
    outcome = await failed_turn(claude_runtime, tmp_path, {
        "errors": ["Access denied" if rejected else "API Error:\x00 401"],
        "result": "API Error: 401" if rejected else "",
    })
    assert (await db.get_credential(credential))["needs_reconnect"] is rejected
    assert not any(outcome.recovery.values())
    if rejected:
        assert outcome.code == "auth_expired"
        assert outcome.message.endswith("\nAccess denied")
    else:
        assert outcome.code is None
        assert outcome.message == "API Error: 401"


async def test_retry_shows_safe_attempt_diagnostic_then_one_success(claude_runtime, tmp_path, monkeypatch):
    manager, db, session, _, events = claude_runtime
    monkeypatch.setattr(type(manager), "_TRANSIENT_RETRY_BASE_DELAY", 0.0)
    monkeypatch.setattr(settings, "auth_token", "literal-retry-value")
    plan = tmp_path / "claude-plan.json"
    plan.write_text('{"hold": true}')
    receipt = await manager.start_message(session.id, "Resume this turn")
    current = (await inputs(tmp_path, 1))[0]["input"]["uuid"]
    # The peer records stdin before reading the plan and sending init.
    await until(lambda: session.claude_session_id == SID)
    plan.unlink()
    inject(tmp_path, {"type": "result", "subtype": "error_during_execution", "is_error": True,
                      "session_id": SID, "user_message_uuid": current,
                      "errors": [f"Try later {settings.auth_token}"], "result": "API Error: 503"})
    completion = await asyncio.wait_for(receipt.wait(), 4)
    assert completion.outcome.status == "success" and completion.outcome.message is None
    assert completion.outcome.recovery["transient"] == 1
    rows = await db.load_messages(session.id)
    for records in (events, rows):
        diagnostic, = [r["content"] for r in records
                       if r["type"] == "recovery" and r["content"]["code"] == "attempt_failed"]
        assert diagnostic["request_id"] == receipt.request_id
        assert diagnostic["message"] == "Try later [redacted]"
        assert sum(r.get("content") == "Native answer" for r in records) == 1
    assert (await db.read_session_result(session.id, receipt.request_id)).reply_text() == "Native answer"


async def test_auth_retry_without_result_keeps_only_the_safe_error(claude_runtime, tmp_path, monkeypatch):
    _, db, session, _, events = claude_runtime
    secret = "literal-login-value "
    monkeypatch.setattr(settings, "auth_token", "401")
    credential = await bind_credential(claude_runtime, secret)
    outcome = await failed_turn(claude_runtime, tmp_path, {
        "type": "system", "subtype": "api_retry", "error_status": 401, "error": f"Rejected {secret}",
    })
    assert outcome.code == "auth_expired"
    assert (await db.get_credential(credential))["needs_reconnect"]
    for records in (events, await db.load_messages(session.id)):
        diagnostic, = [r["content"]["message"] for r in records if r["type"] == "recovery"]
        assert "Rejected [redacted]" in diagnostic and secret not in diagnostic
        assert outcome.message.endswith("\n" + diagnostic)
    assert secret.strip() not in outcome.message and "api_retry" not in outcome.message


async def test_cold_auth_error_before_first_write_masks_live_and_saved_diagnostic(
    claude_runtime, tmp_path, monkeypatch,
):
    manager, db, session, _, _ = claude_runtime
    secret = "cold-attempt-literal"
    await bind_credential(claude_runtime, secret)
    entering, release = asyncio.Event(), asyncio.Event()
    write = HarnessRun.write_business_input

    async def hold_write(run, scope, data, **kwargs):
        entering.set()
        await release.wait()
        await write(run, scope, data, **kwargs)

    monkeypatch.setattr(HarnessRun, "write_business_input", hold_write)
    bearer = await UserManager(db).issue_token(session.user_id)
    async with connection(manager, bearer) as browser:
        receipt = await manager.start_message(session.id, "Never sent")
        try:
            await asyncio.wait_for(entering.wait(), 3)
            inject(tmp_path, {"type": "system", "subtype": "api_retry", "error_status": 401,
                              "error": f"Rejected {secret}"})
            live = await receipt_frame(browser[1], "recovery")
        finally:
            release.set()
        completion = await asyncio.wait_for(receipt.wait(), 4)
    assert completion.outcome.status == "failed"
    assert not (tmp_path / "claude-inputs.jsonl").exists()
    saved, = [row for row in await db.load_messages(session.id) if row["type"] == "recovery"]
    assert saved["content"]["request_id"] == live["request_id"] == receipt.request_id
    assert saved["content"]["message"] == live["message"] == live["content"]["message"]
    assert "Rejected [redacted]" in live["message"] and secret not in live["message"]


@pytest.mark.parametrize("timing", ["idle", "second"])
@pytest.mark.parametrize("old_error", [
    "API Error: 401 Invalid authentication credentials", "No conversation found with session ID: held", "overloaded_error",
])
async def test_delayed_stderr_does_not_classify_next_attempt(manager, tmp_path, monkeypatch, timing, old_error):
    credential = await _bind_credential(manager, "claude-code")
    agent = await manager.db.get_system_agent()
    session = await manager.create_session(agent["id"], "diagnostics", str(tmp_path), credential_id=credential)
    peer = tmp_path / "peer.py"
    peer.write_text('''import json, pathlib, sys, time
for index, line in enumerate(sys.stdin):
    if index == 0:
        print(json.dumps({"type":"result", "session_id":"held", "is_error":False}), flush=True)
        if sys.argv[1] == "idle": print(sys.argv[2], file=sys.stderr, flush=True)
    else:
        if sys.argv[1] == "second": print(sys.argv[2], file=sys.stderr, flush=True)
        pathlib.Path("second").touch()
        while not pathlib.Path("release").exists(): time.sleep(.005)
        print(json.dumps({"type":"result", "is_error":True,"errors":["unrelated failure"]}), flush=True)
''')
    harness = get_harness("claude-code")
    monkeypatch.setattr(harness, "profile", replace(harness.profile, activity_observer=None,
        build_turn_argv=lambda ctx: ([sys.executable, str(peer), timing, old_error], {"cwd": ctx.working_dir})))
    first = await manager.start_message(session.id, "first")
    assert (await asyncio.wait_for(first.wait(), 4)).outcome.status == "success"
    await manager.await_session_execution(session.id)
    original = session._run.backend
    second = await manager.start_message(session.id, "second")
    try:
        await until(lambda: (tmp_path / "second").exists())
        assert session._run.backend is original
    finally:
        (tmp_path / "release").touch()
    completion = await asyncio.wait_for(second.wait(), 4)
    assert completion.outcome.status == "failed"
    assert completion.outcome.message == "unrelated failure"
    assert completion.outcome.code not in {"auth_expired", "auth_failed", "transient_exhausted", "stale_session", "recovery_unproven"}
    assert not any(completion.outcome.recovery.values())
    assert not (await manager.db.get_credential(credential))["needs_reconnect"]
