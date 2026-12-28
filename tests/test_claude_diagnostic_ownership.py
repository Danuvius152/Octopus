"""Claude failures through the original request, browser socket and saved history."""

import asyncio
import json
import sys
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from server.config import settings
from server.harness import HarnessRun, get_harness
from server.harness import run as run_module
from server.harness.claude_code import ClaudeDriver
from server.harness.events import HarnessPreparationError
from server.harness.profile import McpServerEntry
from server.users import UserManager
from tests.claude_runtime import SID, inject, inputs
from tests.claude_runtime import claude_runtime as claude_runtime
from tests.native_app_server import until
from tests.session_runtime import wait_dispatch_idle
from tests.test_session_manager import _bind_credential
from tests.test_session_manager import manager as manager
from tests.websocket_client import connection, frame, receipt_frame


def mcp_token(sent):
    argv = sent["argv"]
    servers = json.loads(argv[argv.index("--mcp-config") + 1])["mcpServers"]
    header = next(iter(servers.values()))["headers"]["Authorization"]
    assert header.startswith("Bearer ")
    return header.removeprefix("Bearer ")


async def through_result(outgoing):
    live = []
    while not live or live[-1]["type"] != "result":
        live.append(await frame(outgoing))
    return live


async def failed_turn(claude_runtime, tmp_path, payload, *, forbidden=()):
    manager, db, session, _, _ = claude_runtime
    (tmp_path / "claude-plan.json").write_text('{"hold": true}')
    bearer = await UserManager(db).issue_token(session.user_id)
    async with connection(manager, bearer) as browser:
        receipt = await manager.start_message(session.id, "Explain the failure")
        sent, = await inputs(tmp_path, 1)
        current = sent["input"]["uuid"]
        token = mcp_token(sent)
        if callable(payload):
            payload = payload(token)
        if "type" not in payload:
            payload = {"type": "result", "subtype": "error_during_execution", "is_error": True, **payload}
        inject(tmp_path, {"session_id": SID, "user_message_uuid": current, **payload})
        completion = await asyncio.wait_for(receipt.wait(), 4)
        live = await through_result(browser[1])
        terminal = live[-1]
    rows = await db.load_messages(session.id)
    for record in (completion, live, rows):
        assert token not in str(record) and token[-20:] not in str(record)
        for value in forbidden:
            assert value not in str(record)
    saved, = [row for row in rows if row["type"] == "result"]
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


async def test_failure_masks_assembled_mcp_and_inherited_auth(claude_runtime, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "local-auth-value")
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "Authorization: bearer private-header-value\n"
                       "X-Access-Token: opaque-gateway-value\nX-Secret: private-route\nX-Region: east")
    harness = get_harness("claude-code")
    render = harness.profile.build_turn_argv

    def with_connectors(context):
        context.mcp_servers.extend([
            McpServerEntry(key="second", url="http://localhost/mcp", credential="second-installation"),
            McpServerEntry(key="local", command="local", env={"API_KEY": "stdio-value", "REGION": "east"}),
        ])
        return render(context)

    monkeypatch.setattr(harness, "profile", replace(harness.profile, build_turn_argv=with_connectors))
    outcome = await failed_turn(claude_runtime, tmp_path, lambda token: {
        "errors": [f"Access denied {token}", f"Authorization: Bearer {token}", "Account local-auth-value",
                   "east second-installation stdio-value private-header-value", "opaque-gateway-value private-route"],
    })
    assert outcome.message == ("Access denied [redacted]\nAuthorization: Bearer [redacted]\nAccount [redacted]"
                               "\neast [redacted] [redacted] [redacted]\n[redacted] [redacted]")


async def test_inherited_short_value_cannot_disable_field_masking(claude_runtime, tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Secret: token")
    outcome = await failed_turn(claude_runtime, tmp_path, {
        "errors": ["Denied access_token=legacy-private-value", "Retry refresh_token=", "second-private-value",
                   "Region east"],
    }, forbidden=("legacy-private-value", "second-private-value"))
    assert outcome.message == ("Denied access_[redacted]=[redacted]\n"
                               "Retry refresh_[redacted]=\n[redacted]\nRegion east")


async def test_split_mcp_token_is_masked_before_generic_rules_and_truncation(claude_runtime, tmp_path):
    def failure(token):
        return {"errors": [f"Denied {token[:24]}", token[24:60], token[60:] + " for this account",
                           "x" * 1930 + " Bearer " + token[:48], "\x01" + token[48:]]}

    outcome = await failed_turn(claude_runtime, tmp_path, failure)
    assert outcome.message == "Denied [redacted] for this account\n" + "x" * 1930 + " Bearer [redacted]"


async def test_mcp_fallback_is_masked_before_truncation(claude_runtime, tmp_path):
    outcome = await failed_turn(claude_runtime, tmp_path, lambda token: {
        "errors": [None], "result": "x" * 1990 + token + "tail",
    })
    assert outcome.message == "x" * 1990 + "[redacted]…"


@pytest.mark.parametrize("include_session", [False, True], ids=["implicit", "explicit"])
async def test_unlabelled_legacy_result_keeps_the_bound_history(claude_runtime, tmp_path, include_session):
    manager, db, session, _, _ = claude_runtime
    (tmp_path / "claude-plan.json").write_text('{"hold": true}')
    receipt = await manager.start_message(session.id, "Legacy producer")
    await inputs(tmp_path, 1)
    await until(lambda: session.claude_session_id == SID)
    inject(tmp_path, {"type": "system", "subtype": "init", "session_id": "other"},
           {"type": "result", "is_error": True, "errors": ["Original failure"],
            **({"session_id": SID} if include_session else {})})
    outcome = (await asyncio.wait_for(receipt.wait(), 4)).outcome
    assert outcome.status == "failed" and outcome.message == "Original failure"
    assert session.claude_session_id == await db.get_session_resume_id(session.id) == SID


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


@pytest.mark.parametrize("example", ["ordinary", "request timed out", "API Error: 401"])
async def test_invalid_request_ignores_tool_arguments(claude_runtime, tmp_path, example):
    _, db, _, starts, _ = claude_runtime
    credential = await bind_credential(claude_runtime, "original-key")
    outcome = await failed_turn(claude_runtime, tmp_path, {
        "error_status": 400, "errors": ["API Error: 400 invalid request"],
        "tool_input": {"example": f"private-sample {example}"},
    }, forbidden=("private-sample",))
    assert not (await db.get_credential(credential))["needs_reconnect"]
    assert outcome.message == "API Error: 400 invalid request"
    assert not any(outcome.recovery.values())
    assert len(starts) == 1


@pytest.mark.parametrize(("status", "example", "issue"), [
    (400, "ordinary", None), (400, "request timed out", None), (400, "API Error: 401", None),
    (401, "ordinary", None), (401, "ordinary", "fatal_protocol_error"), (503, "ordinary", "invalid_json"),
])
async def test_provider_rejection_at_idle_deadline(claude_runtime, tmp_path, monkeypatch, status, example, issue):
    manager, db, session, starts, events = claude_runtime
    credential = await bind_credential(claude_runtime, "active-key")
    monkeypatch.setattr(settings, "turn_idle_timeout_seconds", 60)
    monkeypatch.setattr(settings, "turn_idle_max_retries", 1)
    monkeypatch.setattr(settings, "turn_max_seconds", 0)
    plan = tmp_path / "claude-plan.json"
    plan.write_text('{"hold":true}')
    receipt = await manager.start_message(session.id, "Do this once")
    sent, = await inputs(tmp_path, 1)
    await until(lambda: session.claude_session_id == SID)
    plan.unlink()  # A mistaken retry would complete successfully.
    attempt = manager._session_owners[id(session)].runtime.current.attempt
    if issue:
        attempt.backend.note_protocol_issue(issue)
    # Advance the transport clock at the terminal, before the Owner handles it.
    monkeypatch.setattr(run_module, "time", SimpleNamespace(time=time.time, monotonic=lambda: time.monotonic() + 61))
    inject(tmp_path, {"type": "result", "subtype": "error_during_execution", "is_error": True,
                      "session_id": SID, "user_message_uuid": sent["input"]["uuid"],
                      "terminal_reason": "api_error", "api_error_status": status,
                      "errors": ["Provider denied the request"],
                      "tool_input": {"sample": f"private-sample {example}"}})
    outcome = (await asyncio.wait_for(receipt.wait(), 4)).outcome
    assert attempt.timeout == ("idle", 60)
    assert outcome.status == "failed" and len(starts) == 1
    assert not any(outcome.recovery.values())
    assert (await db.get_credential(credential))["needs_reconnect"] is (status == 401)
    if issue:
        assert outcome.code == ("protocol_failed" if issue == "fatal_protocol_error" else "protocol_incomplete")
    elif status == 401:
        assert outcome.code == "auth_expired"
    assert "Provider denied the request" in outcome.message
    for records in (events, await db.load_messages(session.id), outcome):
        assert "private-sample" not in str(records)


@pytest.mark.parametrize("code", ["invalid_request_error", "model_not_found", "permission_denied", "quota_exceeded"])
async def test_preparation_refusal_blocks_transient_retry(claude_runtime, tmp_path, monkeypatch, code):
    manager, db, session, starts, _ = claude_runtime
    credential = await bind_credential(claude_runtime, "current-key")

    def refuse(driver, context, env):
        raise HarnessPreparationError("API Error: 401 while service unavailable", error_code=code)

    monkeypatch.setattr(ClaudeDriver, "bind_launch", refuse)
    receipt = await manager.start_message(session.id, "Never sent")
    outcome = (await asyncio.wait_for(receipt.wait(), 4)).outcome
    assert outcome.status == "failed" and outcome.code == "preparation_failed"
    assert outcome.provider_code == code and not any(outcome.recovery.values())
    assert len(starts) == 1 and not (tmp_path / "claude-inputs.jsonl").exists()
    assert not (await db.get_credential(credential))["needs_reconnect"]


@pytest.mark.parametrize(("associated", "status"), [(False, 401), (True, 400), (True, 401), (True, 503)])
async def test_compact_failure_requires_original_input_and_never_continues(claude_runtime, tmp_path, associated, status):
    manager, db, session, _, _ = claude_runtime
    credential = await bind_credential(claude_runtime, "current-key")
    await (await manager.start_message(session.id, "Create history")).wait()
    await wait_dispatch_idle(manager, session.id)
    (tmp_path / "claude-plan.json").write_text('{"compact_mode":"hold"}')
    receipt = await manager.start_compact(session.id, client_request_id="compact-original")
    current = (await inputs(tmp_path, 2))[-1]["input"]["uuid"]
    inject(tmp_path, {"type": "result", "session_id": SID if associated else "foreign-history",
                      **({"user_message_uuid": current} if associated else {}),
                      "subtype": "error_during_execution", "local_command": "compact", "is_error": True,
                      "error_status": status, "errors": ["API Error: 401"]})
    outcome = (await asyncio.wait_for(receipt.wait(), 4)).outcome
    assert outcome.status == "failed" and not any(outcome.recovery.values())
    assert (await db.get_credential(credential))["needs_reconnect"] is (associated and status == 401)
    assert session.claude_session_id == await db.get_session_resume_id(session.id) == SID
    assert len(await inputs(tmp_path, 2)) == 2


@pytest.mark.parametrize("bind_with_init", [False, True], ids=["result", "init"])
async def test_anonymous_result_stays_consumed_after_first_history_binding(claude_runtime, tmp_path, bind_with_init):
    manager, db, session, _, _ = claude_runtime
    (tmp_path / "claude-plan.json").write_text('{"hold": true, "skip_init": true}')
    anonymous = {"type": "result", "uuid": "original", "is_error": False}
    first = await manager.start_message(session.id, "Anonymous opening")
    await inputs(tmp_path, 1)
    inject(tmp_path, anonymous)
    assert (await asyncio.wait_for(first.wait(), 4)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert await db.get_session_resume_id(session.id) is None

    second = await manager.start_message(session.id, "Establish history")
    await inputs(tmp_path, 2)
    if bind_with_init:
        inject(tmp_path, {"type": "system", "subtype": "init", "session_id": SID})
    inject(tmp_path, {"type": "result", "session_id": SID, "uuid": "second", "is_error": False})
    assert (await asyncio.wait_for(second.wait(), 4)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    assert await db.get_session_resume_id(session.id) == SID

    third = await manager.start_message(session.id, "Current request")
    sent = await inputs(tmp_path, 3)
    assert len({record["pid"] for record in sent}) == 1
    current = {"session_id": SID, "user_message_uuid": sent[-1]["input"]["uuid"]}
    inject(tmp_path, anonymous,
           {**current, "type": "assistant", "message": {"id": "current",
               "content": [{"type": "text", "text": "Third reply"}]}},
           {**current, "type": "result", "subtype": "success", "is_error": False, "result": "Third reply"})
    assert (await asyncio.wait_for(third.wait(), 4)).outcome.status == "success"
    assert (await db.read_session_result(session.id, third.request_id)).reply_text() == "Third reply"


@pytest.mark.parametrize("result_only", [False, True], ids=["init", "held-without-init"])
async def test_foreign_frames_cannot_end_or_redirect_the_first_tagged_answer(claude_runtime, tmp_path, result_only):
    manager, db, session, _, events = claude_runtime
    credential = await bind_credential(claude_runtime, "valid-account")
    plan = tmp_path / "claude-plan.json"
    plan.write_text(json.dumps({"hold": True, "skip_init": result_only}))
    if result_only:
        first = await manager.start_message(session.id, "Start without init")
        await inputs(tmp_path, 1)
        inject(tmp_path, {"type": "result", "session_id": SID, "is_error": False})
        assert (await asyncio.wait_for(first.wait(), 4)).outcome.status == "success"
        await wait_dispatch_idle(manager, session.id)
    receipt = await manager.start_message(session.id, "Use the bound history")
    sent = await inputs(tmp_path, 2 if result_only else 1)
    assert sent[0]["pid"] == sent[-1]["pid"]
    current = sent[-1]["input"]["uuid"]
    await until(lambda: session.claude_session_id == SID)
    foreign = "foreign-history"
    inject(tmp_path,
        {"type": "result", "session_id": foreign, "is_error": True, "errors": ["foreign failure"]},
        {"type": "system", "subtype": "api_retry", "session_id": foreign, "error_status": 401},
        {"type": "system", "subtype": "api_retry", "session_id": SID, "error_status": 401,
         "origin": {"kind": "task-notification"}},
        {"type": "result", "session_id": SID, "user_message_uuid": current, "user_message_uuids": [current, "unknown"],
         "is_error": True, "error_status": 401},
        {"type": "result", "session_id": SID, "user_message_uuid": "", "is_error": True, "error_status": 401},
        {"type": "system", "subtype": "init", "session_id": foreign},
        {"type": "assistant", "session_id": foreign,
         "message": {"id": "other", "content": [{"type": "text", "text": "foreign answer"}]}},
        {"type": "assistant", "session_id": SID, "user_message_uuid": current,
         "message": {"id": "answer", "content": [{"type": "text", "text": "Still running"}]}})
    await until(lambda: receipt.completion or any(e.get("content") == "Still running" for e in events))
    assert receipt.completion is None
    assert await db.get_session_resume_id(session.id) == SID
    inject(tmp_path, {"type": "result", "session_id": SID, "user_message_uuid": current,
                      "subtype": "success", "is_error": False, "result": "Still running"})
    outcome = (await asyncio.wait_for(receipt.wait(), 4)).outcome
    assert outcome.status == "success" and not any(outcome.recovery.values())
    assert not (await db.get_credential(credential))["needs_reconnect"]
    assert (await db.read_session_result(session.id, receipt.request_id)).reply_text() == "Still running"
    for records in (events, await db.load_messages(session.id)):
        assert "foreign" not in str(records)
        assert sum(r["type"] == "result" for r in records) == len(sent)
    await wait_dispatch_idle(manager, session.id)
    await manager.stop_all_held_processes()
    # A matching opening UUID cannot override the history supplied to --resume.
    plan.write_text(json.dumps({"init_session_id": foreign, "tag_init": True, "hold": True}))
    resumed = await manager.start_message(session.id, "Continue")
    argv = (await inputs(tmp_path, len(sent) + 1))[-1]["argv"]
    assert argv[argv.index("--resume") + 1] == SID
    inject(tmp_path, {"type": "result", "is_error": False})
    assert (await asyncio.wait_for(resumed.wait(), 4)).outcome.status == "success"
    assert session.claude_session_id == await db.get_session_resume_id(session.id) == SID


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


async def test_multiline_credential_split_away_from_its_newline(claude_runtime, tmp_path, monkeypatch):
    await bind_credential(claude_runtime, "joined-provider\nvalue-over-the-limit")
    # Masking this shorter credential first must not strand the longer one's tail.
    monkeypatch.setattr(settings, "auth_token", "provider")
    outcome = await failed_turn(claude_runtime, tmp_path, {
        "errors": ["Denied joined-", "provider\nvalue-over-the-limit in region",
                   "joined-", "provider", "value-over-the-limit",
                   "x" * 1951 + "joined-", "provider\nvalue-over-the-limit", "end"],
    })
    assert "joined-" not in outcome.message and "value-over" not in outcome.message
    assert outcome.message == "Denied [redacted] in region\n[redacted]\n" + "x" * 1951 + "[redacted]…"


async def test_raw_bearer_separator_is_recognized_before_display_cleanup(claude_runtime, tmp_path):
    outcome = await failed_turn(claude_runtime, tmp_path, lambda token: {
        "errors": ["Denied Bearer\rlegacy-private-value", f"Bearer {token[:48]}\x01{token[48:]}", "Public detail"],
    })
    assert outcome.message == "Denied Bearer [redacted]\nBearer [redacted]\nPublic detail"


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
    bearer = await UserManager(db).issue_token(session.user_id)
    async with connection(manager, bearer) as browser:
        receipt = await manager.start_message(session.id, "Resume this turn")
        sent, = await inputs(tmp_path, 1)
        token = mcp_token(sent)
        # The peer records stdin before reading the plan and sending init.
        await until(lambda: session.claude_session_id == SID)
        plan.unlink()
        inject(tmp_path, {"type": "result", "subtype": "error_during_execution", "is_error": True,
                          "session_id": SID, "user_message_uuid": sent["input"]["uuid"],
                          "errors": [f"Try later {settings.auth_token} {token}"], "result": "API Error: 503"})
        completion = await asyncio.wait_for(receipt.wait(), 4)
        live = await through_result(browser[1])
    assert completion.outcome.status == "success" and completion.outcome.message is None
    assert completion.outcome.recovery["transient"] == 1
    rows = await db.load_messages(session.id)
    for records in (events, live, rows):
        assert token not in str(records)
        diagnostic, = [r["content"] for r in records
                       if r["type"] == "recovery" and r["content"]["code"] == "attempt_failed"]
        assert diagnostic["request_id"] == receipt.request_id
        assert diagnostic["message"] == "Try later [redacted] [redacted]"
        assert sum(r.get("content") == "Native answer" for r in records) == 1
    assert (await db.read_session_result(session.id, receipt.request_id)).reply_text() == "Native answer"


@pytest.mark.parametrize("reject_current", [False, True])
async def test_reused_process_requires_current_input_for_api_retry(claude_runtime, tmp_path, reject_current):
    manager, db, session, _, events = claude_runtime
    credential = await bind_credential(claude_runtime, "current-key")
    first = await manager.start_message(session.id, "First")
    assert (await first.wait()).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    (tmp_path / "claude-plan.json").write_text('{"hold": true}')
    second = await manager.start_message(session.id, "Second")
    old, new = await inputs(tmp_path, 2)
    assert old["pid"] == new["pid"]
    current = new["input"]["uuid"]
    retry = {"type": "system", "subtype": "api_retry", "session_id": SID, "error_status": 401}
    inject(tmp_path, {**retry, "user_message_uuid": old["input"]["uuid"], "error": "previous input"},
           {**retry, "error": "unattributed retry"},
           {**retry, "user_message_uuid": current, "error_status": 400, "error": "authentication_failed"},
           {**retry, "user_message_uuid": current, "error": "current rejection"} if reject_current else
           {"type": "result", "session_id": SID, "user_message_uuid": current, "is_error": False})
    outcome = (await asyncio.wait_for(second.wait(), 4)).outcome
    assert outcome.status == ("failed" if reject_current else "success")
    if reject_current:
        assert outcome.code == "auth_expired" and "current rejection" in outcome.message
    assert not any(outcome.recovery.values())
    assert (await db.get_credential(credential))["needs_reconnect"] is reject_current
    for records in (events, await db.load_messages(session.id)):
        assert "unattributed retry" not in str(records) and "previous input" not in str(records)


async def test_auth_retry_without_result_keeps_only_the_safe_error(claude_runtime, tmp_path, monkeypatch):
    _, db, session, _, events = claude_runtime
    secret = "literal-login-value "
    monkeypatch.setattr(settings, "auth_token", "401")
    credential = await bind_credential(claude_runtime, secret)
    outcome = await failed_turn(claude_runtime, tmp_path, lambda token: {
        "type": "system", "subtype": "api_retry", "error_status": 401, "error": f"Rejected {secret} {token}",
    })
    assert outcome.code == "auth_expired"
    assert (await db.get_credential(credential))["needs_reconnect"]
    for records in (events, await db.load_messages(session.id)):
        diagnostic, = [r["content"]["message"] for r in records if r["type"] == "recovery"]
        assert "Rejected [redacted] [redacted]" in diagnostic and secret not in diagnostic
        assert outcome.message.endswith("\n" + diagnostic)
    assert secret.strip() not in outcome.message and "api_retry" not in outcome.message


@pytest.mark.parametrize("peer_exits", [False, True])
async def test_cold_auth_error_before_first_write_masks_live_and_saved_diagnostic(
    claude_runtime, tmp_path, monkeypatch, peer_exits,
):
    manager, db, session, _, _ = claude_runtime
    secret = "cold-attempt-literal"
    credential = await bind_credential(claude_runtime, secret)
    entering, release = asyncio.Event(), asyncio.Event()
    write = HarnessRun.write_business_input

    async def hold_write(run, scope, data, **kwargs):
        entering.set()
        await release.wait()
        await write(run, scope, data, **kwargs)

    if peer_exits:
        bind = HarnessRun.bind_business_write

        def hold_guard(run, guard):
            async def wait_for_close(send):
                stdin = run._process.stdin
                entering.set()
                await release.wait()
                await until(stdin.is_closing)
                if guard:
                    await guard(send)
                else:
                    send()
            bind(run, wait_for_close)

        monkeypatch.setattr(HarnessRun, "bind_business_write", hold_guard)
    else:
        monkeypatch.setattr(HarnessRun, "write_business_input", hold_write)
    bearer = await UserManager(db).issue_token(session.user_id)
    async with connection(manager, bearer) as browser:
        receipt = await manager.start_message(session.id, "Never sent")
        try:
            await asyncio.wait_for(entering.wait(), 3)
            inject(tmp_path, {"type": "system", "subtype": "api_retry", "error_status": 401,
                              "error": f"Rejected {secret}"}, *([{"__exit": True}] if peer_exits else []))
            live = await receipt_frame(browser[1], "recovery")
        finally:
            release.set()
        completion = await asyncio.wait_for(receipt.wait(), 4)
    assert completion.outcome.status == "failed"
    assert completion.outcome.code == "auth_expired" and (await db.get_credential(credential))["needs_reconnect"]
    assert not any(completion.outcome.recovery.values())
    assert not (tmp_path / "claude-inputs.jsonl").exists()
    saved, = [row for row in await db.load_messages(session.id) if row["type"] == "recovery"]
    assert saved["content"]["request_id"] == live["request_id"] == receipt.request_id
    assert saved["content"]["message"] == live["message"] == live["content"]["message"]
    assert "Rejected [redacted]" in live["message"] and secret not in live["message"]


@pytest.mark.parametrize("status,tagged", [(401, False), (503, False), (401, True)])
async def test_legacy_result_requires_current_input_for_failure_evidence(
    claude_runtime, tmp_path, status, tagged, monkeypatch,
):
    manager, db, session, starts, _ = claude_runtime
    monkeypatch.setattr(manager, "_TRANSIENT_RETRY_BASE_DELAY", .001)
    credential = await bind_credential(claude_runtime, "current-key")
    plan = tmp_path / "claude-plan.json"
    plan.write_text('{"hold": true}')
    first = await manager.start_message(session.id, "First")
    await inputs(tmp_path, 1)
    inject(tmp_path, {"type": "result", "session_id": SID, "uuid": "first", "is_error": False})
    assert (await asyncio.wait_for(first.wait(), 4)).outcome.status == "success"
    await wait_dispatch_idle(manager, session.id)
    second = await manager.start_message(session.id, "Second")
    old, new = await inputs(tmp_path, 2)
    assert old["pid"] == new["pid"]
    plan.unlink()
    inject(tmp_path, {"type": "result", "session_id": SID, "uuid": "unseen", "is_error": True,
                      "api_error_status": status, "errors": [f"API Error: {status}"],
                      **({"user_message_uuid": new["input"]["uuid"]} if tagged else {})})
    outcome = (await asyncio.wait_for(second.wait(), 4)).outcome
    assert outcome.status == "failed" and not any(outcome.recovery.values())
    assert outcome.code == ("auth_expired" if tagged else None)
    assert (await db.get_credential(credential))["needs_reconnect"] is tagged
    assert len(starts) == 1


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
    monkeypatch.setattr(harness, "profile", replace(harness.profile,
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
