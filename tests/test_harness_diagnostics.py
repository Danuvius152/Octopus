"""Local runtime diagnostics retain details while excluding credentials."""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import sys
from dataclasses import replace
from typing import Any

import pytest

from server.config import settings
from server.diagnostics import DiagnosticStream, diagnostic_text
from server.harness import (
    EventParser,
    Harness,
    HarnessCredential,
    HarnessEvent,
    HarnessOneshotError,
    OneshotAdapter,
    OneShotContext,
    ParseOutput,
    RunConfig,
    RuntimeProfile,
    TurnContext,
    get_harness,
)
from server.harness.claude_code import ClaudeEventParser
from server.harness.codex import CodexExecDriver
from server.harness.driver import ArgvDriver
from tests.harness_profiles import process_profile

PRIVATE_PROMPT = "PRIVATE-PROMPT-46-原始输入\n第二行"
PRIVATE_PERSONA = "PRIVATE-PERSONA-46-私有指令"
PRIVATE_TOKEN = "PRIVATE-TOKEN-46-credential"
PRIVATE_TAIL = "PRIVATE-TAIL-46-原生后续"


def test_known_values_cannot_disable_log_credential_detection():
    text = "Denied access_token=legacy-private-value and Bearer other-private-value in region east\n"
    secrets = ("token", "Bear")
    expected = "Denied access_[redacted]=[redacted] and [redacted]er [redacted] in region east\n"
    assert diagnostic_text(text, secrets=secrets) == expected
    stream = DiagnosticStream(secrets)
    assert "".join(stream.feed(text[:15]) + stream.feed(text[15:], final=True)) == expected


def test_cookie_body_cannot_start_a_credential_in_the_next_log_line():
    text = "Cookie: session=private; token=\nVisible detail"
    assert diagnostic_text(text, secrets=("token",)) == "Cookie: [redacted]\nVisible detail"


@pytest.mark.parametrize("secrets", [(), ("X-Api-Key",), ("X-Api", "Api-Key")])
def test_stderr_cuts_respect_overlapping_labels_and_values(secrets):
    text = "X-Api-Key=opaque-private-value\nRegion east".ljust(257, ".")
    stream = DiagnosticStream(secrets)
    logged = "".join(stream.feed(text) + stream.feed("", final=True))
    assert "opaque-private-value" not in logged
    assert "[redacted]" in logged and "Region east" in logged


def test_stderr_overlap_preserves_unfinished_quoted_value_across_reads():
    stream = DiagnosticStream(("X-Api-Key",))
    logged = "".join(stream.feed('X-Api-Key="'.ljust(257, "s"))
                     + stream.feed(' private tail"\nRegion east', final=True))
    assert "private tail" not in logged and "s" * 10 not in logged
    assert "[redacted]" in logged and "Region east" in logged


@pytest.mark.parametrize("split", [0, 1, 3])
def test_stderr_masked_suffix_can_start_a_field_in_the_next_read(split):
    secret = "a" * 253 + "X"
    secrets = (secret, "X-Api")
    first = secret + "-Api"
    tail = "-Key=opaque-private-value\nRegion east"
    expected = diagnostic_text(first + tail, secrets=secrets)
    assert expected == "[redacted]-Key=[redacted]\nRegion east"
    stream = DiagnosticStream(secrets)
    logged = stream.feed(first + tail[:split]) + stream.feed(tail[split:], final=True)
    assert "".join(logged) == expected


def test_continuous_stderr_overlaps_do_not_republish_consumed_text():
    stream = DiagnosticStream(("abab", "baba"))
    logged = stream.feed("ab" * 200)
    assert logged == ["[redacted]"]
    for _ in range(32):
        logged.extend(stream.feed("ab" * 200))
    logged.extend(stream.feed("ab\nRegion east", final=True))
    assert "".join(logged) == "[redacted]\nRegion east"


def test_stderr_overlapping_authorization_waits_for_the_bearer_scheme():
    secret = "a" * 253 + "X"
    for split in range(1, len("Bearer") + 1):
        stream = DiagnosticStream((secret, "X-Auth"))
        first = stream.feed(secret + "-Authorization: " + "Bearer"[:split])
        tail = stream.feed("Bearer"[split:] + " opaque-private-value\nRegion east", final=True)
        logged = "".join(first + tail)
        assert "opaque-private-value" not in logged and "Region east" in logged
        assert "a" * 10 not in logged and "X-Auth" not in logged


@pytest.mark.parametrize("final", [False, True])
def test_stderr_cookie_continuation_cannot_restore_a_registered_label(final):
    stream = DiagnosticStream(("Set-Cookie",))
    logged = "".join(stream.feed("Set-Cookie: ".ljust(257, "s"), final=final))
    if not final:
        logged += "".join(stream.feed(" private tail\nRegion east", final=True))
        assert "Region east" in logged
    assert "Set-Cookie" not in logged and "private tail" not in logged and "s" * 10 not in logged
    assert "[redacted]" in logged


@pytest.mark.parametrize("name", ["Cookie", "Set-Cookie"])
def test_cookie_headers_mask_complete_values_across_diagnostic_reads(name):
    secret = "private-cookie-payload-" * 1000
    header = f"{name}: first=public; session_id={secret}; Expires=Fri, 24 Jan 2030 00:00:00 GMT"
    suffix = "\r\nFollowing diagnostic"
    stream = DiagnosticStream()
    logged = "".join(
        stream.feed(header[:2]) + stream.feed(header[2:8192])
        + stream.feed(header[8192:]) + stream.feed(suffix, final=True)
    )
    assert "private-cookie-payload-" not in logged
    assert "[redacted]" in logged and suffix in logged
    assert diagnostic_text(header + suffix) == f"{name}: [redacted]" + suffix
    assert diagnostic_text(f'"{name}": "{header[header.index(":") + 2:]}", "message": "visible"') == (
        f'"{name}": "[redacted]", "message": "visible"'
    )


@pytest.mark.parametrize("name", ["Cookie", "Set-Cookie"])
@pytest.mark.parametrize("space", ["", " " * 9000 + "\r\n\t"], ids=["adjacent", "split-label"])
def test_cookie_json_field_keeps_its_identity_and_escape_state_between_reads(name, space):
    stream = DiagnosticStream()
    parts = [
        '{"' + name + '"',
        space,
        ': "first=visible; session_id=' + "cookie-private-first-" * 600 + "\\",
        '"cookie-private-second\\\\',
        '", "status": "diagnostic survives"}\n',
    ]
    logged = "".join(chunk for part in parts for chunk in stream.feed(part)) + "".join(stream.feed("", final=True))
    assert "cookie-private-" not in logged
    assert json.loads(logged) == {name: "[redacted]", "status": "diagnostic survives"}
    assert json.loads(diagnostic_text("".join(parts))) == json.loads(logged)


def test_credential_like_text_inside_cookie_preserves_following_fields():
    source = '{"Set-Cookie":"https://private-cookie-host","Cookie":"private-cookie","status":"visible"}'
    stream = DiagnosticStream()
    logged = "".join(stream.feed(source[:34]) + stream.feed(source[34:], final=True))
    assert json.loads(logged) == {"Set-Cookie": "[redacted]", "Cookie": "[redacted]", "status": "visible"}


class _TranscriptParser(EventParser):
    def parse(self, obj: dict[str, Any]) -> ParseOutput:
        return ParseOutput(
            events=[HarnessEvent(type=obj["type"], raw=obj)],
            end_of_stream=obj["type"] == "result",
        )


def _profile(script: str) -> RuntimeProfile:
    def build_turn_argv(ctx: TurnContext) -> tuple[list[str], dict[str, Any]]:
        return (
            [sys.executable, "-c", script, ctx.prompt, ctx.system_prompt],
            {
                "cwd": ctx.working_dir,
                "env": {**os.environ, "PRIVATE_CREDENTIAL": ctx.credential.secret if ctx.credential else ""},
            },
        )

    return RuntimeProfile(
        backend="synthetic",
        binary=sys.executable,
        tools_prompt="",
        credential_style="env_secret",
        premature_exit_recovery=False,
        new_driver=lambda runtime: ArgvDriver(runtime, _TranscriptParser()),
        build_turn_argv=build_turn_argv,
        oneshot=OneshotAdapter.strict(lambda ctx: ([sys.executable, "-c", script, ctx.prompt], {}), lambda text: text),
    )


async def test_success_diagnostics_preserve_input_stderr_and_native_tail(
    tmp_path, caplog, monkeypatch
):
    caplog.set_level(logging.DEBUG)
    installation_token = "installation-credential-46-success"
    monkeypatch.setattr(settings, "auth_token", installation_token)
    stderr = f"native stderr detail {PRIVATE_TOKEN} {installation_token}\n{'x' * 2500}{PRIVATE_TAIL}"
    script = (
        "import json,os,sys; "
        "print(json.dumps({'type':'receipt','prompt':sys.argv[1],'persona':sys.argv[2],"
        "'credential':os.environ['PRIVATE_CREDENTIAL']}),flush=True); "
        f"print({stderr!r},file=sys.stderr,flush=True); "
        "print('{\"type\":\"result\"}',flush=True); "
        f"print(json.dumps({{'type':'native.tail','content':{PRIVATE_TAIL!r}}}),flush=True)"
    )
    run = Harness(_profile(script)).create_run(
        RunConfig(system_prompt=PRIVATE_PERSONA, mcp_servers=[])
    )
    run.bind_tool_context("request-diagnostics-46", "attempt-diagnostics-46")
    tail = []
    tail_seen = asyncio.Event()

    async def receive_native_tail(event: HarnessEvent) -> None:
        tail.append(event)
        tail_seen.set()

    run.set_idle_handler(receive_native_tail)
    try:
        await run.start(
            PRIVATE_PROMPT,
            str(tmp_path),
            credential=HarnessCredential("synthetic", "api_key", PRIVATE_TOKEN),
        )
        events = await asyncio.wait_for(_collect(run), 3)
        await asyncio.wait_for(tail_seen.wait(), 3)
    finally:
        await run.stop()

    assert [event.type for event in events] == ["receipt", "result"]
    assert events[0].raw["prompt"] == PRIVATE_PROMPT
    assert PRIVATE_PERSONA in events[0].raw["persona"]
    assert events[0].raw["credential"] == PRIVATE_TOKEN
    assert [event.raw for event in tail] == [{"type": "native.tail", "content": PRIVATE_TAIL}]
    assert run.stderr_text == diagnostic_text(stderr, secrets=(PRIVATE_TOKEN, installation_token))
    assert "PRIVATE-PROMPT-46" in caplog.text and PRIVATE_PERSONA in caplog.text
    assert PRIVATE_TOKEN not in caplog.text and installation_token not in caplog.text
    assert "argv=" in caplog.text and f"cwd={tmp_path}" in caplog.text
    stderr_messages = [record.message for record in caplog.records if "CLI stderr" in record.message]
    assert any("native stderr detail" in message for message in stderr_messages)
    stderr_body = "".join(message.split(": ", 1)[1] for message in stderr_messages)
    assert "x" * 2500 + PRIVATE_TAIL in stderr_body
    assert "synthetic" in caplog.text and "request-diagnostics-46" in caplog.text
    assert "exit_code=0" in caplog.text and "elapsed_ms=" in caplog.text


async def test_long_stderr_is_drained_bounded_and_logged_at_default_level(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    script = '''import json, os, sys
sys.stderr.write("x" * (5 * 1024 * 1024))
sys.stderr.write('\\naccess_token="' + "z" * 40000 + '"\\n')
sys.stderr.write("y" * 8180 + os.environ["PRIVATE_CREDENTIAL"] + "\\n后续诊断\\n")
sys.stderr.flush()
print(json.dumps({"type":"result"}), flush=True)
'''
    run = Harness(_profile(script)).create_run(RunConfig(mcp_servers=[]))
    try:
        await run.start("diagnostics", str(tmp_path), credential=HarnessCredential("synthetic", "api_key", PRIVATE_TOKEN))
        await asyncio.wait_for(_collect(run), 5)
    finally:
        await run.stop()
    assert len(run.stderr_text) <= 16384
    assert "后续诊断" in run.stderr_text
    records = [record.getMessage().split(": ", 1)[1] for record in caplog.records
               if record.getMessage().startswith("Harness CLI stderr ")]
    logged = "".join(records)
    assert "x" * (5 * 1024 * 1024) in logged
    assert "后续诊断" in logged and "z" * 32 not in logged
    assert PRIVATE_TOKEN not in logged


async def test_unclosed_quoted_stderr_secret_is_masked_through_eof(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    secret = "first-word second-word secret-tail"
    script = 'import sys; sys.stderr.write(\'access_token="\' + sys.argv[1])'
    run = Harness(_profile(script)).create_run(RunConfig(mcp_servers=[]))
    try:
        await run.start(secret, str(tmp_path))
        await asyncio.wait_for(_collect(run), 3)
    finally:
        await run.stop()
    logged = "".join(record.getMessage() for record in caplog.records if "Harness CLI stderr" in record.getMessage())
    assert "[redacted]" in logged and "second-word" not in logged and "secret-tail" not in logged
    assert "secret-tail" not in run.stderr_text


async def test_long_url_credentials_are_masked_across_stderr_chunks(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    secret = "private-url-password-" * 1100
    script = ('import sys; sys.stderr.write("https://user:" + sys.argv[1] + "@host/path\\n"'
              ' + "后续诊断\\n"); sys.stderr.flush()')
    run = Harness(_profile(script)).create_run(RunConfig(mcp_servers=[]))
    try:
        await run.start(secret, str(tmp_path))
        await asyncio.wait_for(_collect(run), 3)
    finally:
        await run.stop()
    logged = "".join(record.getMessage() for record in caplog.records if "Harness CLI stderr" in record.getMessage())
    assert "private-url-password" not in logged and "private-url-password" not in run.stderr_text
    assert "[redacted]" in logged and "@host/path" in logged and "后续诊断" in logged


async def test_cookie_json_credentials_never_reach_stderr_logs_or_tail(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    value = "opaque-cookie-first-" * 1000 + '"opaque-cookie-tail'
    diagnostic = '{"Cookie"' + " " * 18000 + ": " + json.dumps(value) + ', "status": "still visible"}\n'
    (tmp_path / "diagnostic.txt").write_text(diagnostic)
    script = ('import sys; from pathlib import Path; sys.stderr.write(Path("diagnostic.txt").read_text()); '
              'print(\'{"type":"result"}\', flush=True)')
    run = Harness(_profile(script)).create_run(RunConfig(mcp_servers=[]))
    try:
        await run.start("cookie diagnostic", str(tmp_path))
        await asyncio.wait_for(_collect(run), 3)
    finally:
        await run.stop()
    logged = "".join(record.getMessage().split(": ", 1)[1] for record in caplog.records
                     if record.getMessage().startswith("Harness CLI stderr "))
    for output in (logged, run.stderr_text):
        assert "opaque-cookie-" not in output
        assert json.loads(output) == {"Cookie": "[redacted]", "status": "still visible"}


@pytest.mark.parametrize("prefix", ["refresh_token=", "refresh_token", "Authorization: Bearer", "client_secret="])
async def test_secret_fields_wait_for_values_across_arbitrary_whitespace(tmp_path, caplog, prefix):
    caplog.set_level(logging.INFO)
    suffix = "=unknown-private-value" if prefix == "refresh_token" else "unknown-private-value"
    script = ('import os,sys,time; os.write(2, sys.argv[1].encode()+b" "*20000); time.sleep(.05); '
              f'os.write(2, {suffix!r}.encode()+b"\\nfollowing diagnostic\\n")')
    run = Harness(_profile(script)).create_run(RunConfig(mcp_servers=[]))
    try:
        await run.start(prefix, str(tmp_path))
        await asyncio.wait_for(_collect(run), 3)
    finally:
        await run.stop()
    logged = "".join(record.getMessage() for record in caplog.records if "Harness CLI stderr" in record.getMessage())
    assert "unknown-private-value" not in logged and "unknown-private-value" not in run.stderr_text
    assert "following diagnostic" in logged and len(run.stderr_text) <= 16384


@pytest.mark.parametrize("backend", ["codex", "claude-code"])
async def test_stream_diagnostics_keep_protocol_context_and_mask_credentials(
    backend, tmp_path, caplog
):
    caplog.set_level(logging.DEBUG)
    credential = "run-credential-46-stream"
    malformed = (
        {"type": "item.completed", "item": {"type": "file_change", "changes": [PRIVATE_TOKEN, credential]}}
        if backend == "codex"
        else {"type": "assistant", "message": {"content": [PRIVATE_TOKEN, credential]}}
    )
    final = {"type": "turn.completed" if backend == "codex" else "result"}
    lines = [
        f"WARNING: {PRIVATE_TOKEN} {credential}",
        f'{{"private":"{PRIVATE_TOKEN}","detail":"{credential}"}} trailing',
        json.dumps([PRIVATE_TOKEN]),
        json.dumps(malformed),
        json.dumps({"type": f"{PRIVATE_PERSONA} {credential} Bearer unknown-bearer-46"}),
    ]
    if backend == "claude-code":
        lines.append(json.dumps({
            "type": "system", "subtype": "init", "session_id": "native-session-46",
            "mcp_servers": [
                {"name": PRIVATE_TOKEN, "status": PRIVATE_PERSONA},
                {"name": "secret=namespace-password-46", "status": "failed"},
                {"name": f"namespace-{credential}", "status": f"needs-auth-{credential}"},
            ],
        }))
    lines.append(json.dumps(final))
    script = f"import sys; sys.stdout.write({chr(10).join(lines) + chr(10)!r})"
    profile = process_profile(
        get_harness(backend).profile,
        build_turn_argv=_profile(script).build_turn_argv,
        new_driver=(lambda runtime: ArgvDriver(runtime, ClaudeEventParser())) if backend == "claude-code" else CodexExecDriver,
        activity_observer=None,
    )
    run = Harness(profile).create_run(RunConfig(mcp_servers=[]))
    run.bind_tool_context("request-stream-46", "attempt-stream-46")
    try:
        await run.start(
            PRIVATE_PROMPT,
            str(tmp_path),
            credential=HarnessCredential(backend, "api_key", credential),
        )
        events = await asyncio.wait_for(_collect(run), 3)
    finally:
        await run.stop()

    assert events[-1].type == "result"
    assert run.protocol_issues == {"invalid_json": 2, "parser_exception": 1}
    assert [location["line"] for location in run.protocol_locations] == [2, 3, 4]
    assert all("sha256" in location and "characters" in location for location in run.protocol_locations)
    messages = "\n".join(
        record.message for record in caplog.records if "Harness spawn" not in record.message
    )
    assert PRIVATE_TOKEN in messages and PRIVATE_PERSONA in messages
    assert credential not in caplog.text
    assert "unknown-bearer-46" not in caplog.text
    assert "namespace-password-46" not in caplog.text
    assert backend in caplog.text and "request-stream-46" in caplog.text
    assert "invalid_json" in caplog.text and "parser_exception" in caplog.text
    assert "Traceback (most recent call last):" in messages
    assert "AttributeError: 'str' object has no attribute 'get'" in messages
    assert "in parse" in messages and "trailing" in messages
    assert "Unhandled" in messages
    assert f"WARNING: {PRIVATE_TOKEN} [redacted]" in messages
    if backend == "claude-code":
        assert f"{PRIVATE_TOKEN}={PRIVATE_PERSONA}" in messages
        assert "namespace-[redacted]=needs-auth-[redacted]" in messages


async def test_spawn_failure_diagnostics_preserve_exception_and_its_traceback(
    tmp_path, caplog, monkeypatch
):
    caplog.set_level(logging.DEBUG)
    failure = OSError(errno.E2BIG, f"{PRIVATE_PROMPT} {PRIVATE_TOKEN}")

    async def reject_spawn(*args, **kwargs):
        raise failure

    monkeypatch.setattr(asyncio, "create_subprocess_exec", reject_spawn)
    run = Harness(_profile("pass")).create_run(RunConfig(mcp_servers=[]))
    run.bind_tool_context("request-spawn-46", "attempt-spawn-46")
    try:
        with pytest.raises(OSError) as raised:
            await run.start(
                PRIVATE_PROMPT,
                str(tmp_path),
                credential=HarnessCredential("synthetic", "api_key", PRIVATE_TOKEN),
            )
    finally:
        await run.stop()

    assert raised.value is failure and raised.value.errno == errno.E2BIG
    assert PRIVATE_TOKEN in str(raised.value)
    assert PRIVATE_TOKEN not in caplog.text and PRIVATE_PROMPT in caplog.text
    assert "provider=synthetic" in caplog.text and "request-spawn-46" in caplog.text
    assert "error_type=OSError" in caplog.text and "errno=7" in caplog.text
    assert "Traceback (most recent call last):" in caplog.text
    assert "in reject_spawn" in caplog.text
    assert "OSError: [Errno 7]" in caplog.text


async def test_oneshot_failure_diagnostics_keep_complete_stderr_and_exit_facts(
    tmp_path, caplog, monkeypatch
):
    caplog.set_level(logging.DEBUG)
    installation_token = "installation-credential-46-oneshot"
    monkeypatch.setattr(settings, "auth_token", installation_token)
    detail = f"provider stderr detail {PRIVATE_TOKEN} {installation_token}\n{'z' * 2200}oneshot-end-46"
    script = f"import sys; print(sys.argv[1],file=sys.stderr); print({detail!r},file=sys.stderr); sys.exit(9)"
    with pytest.raises(HarnessOneshotError) as raised:
        await Harness(_profile(script)).run_oneshot(
            OneShotContext(
                prompt=PRIVATE_PROMPT,
                working_dir=str(tmp_path),
                credential=HarnessCredential("synthetic", "api_key", PRIVATE_TOKEN),
            )
        )

    assert raised.value.code == "failed"
    assert PRIVATE_TOKEN not in caplog.text and installation_token not in caplog.text
    assert PRIVATE_PROMPT in caplog.text and "provider stderr detail" in caplog.text
    assert "z" * 2200 + "oneshot-end-46" in caplog.text
    assert "provider=synthetic" in caplog.text
    assert "exit_code=9" in caplog.text and "elapsed_ms=" in caplog.text


@pytest.mark.parametrize("chain", ["cause", "context"])
async def test_native_tail_handler_failure_preserves_full_exception_chain(
    chain, tmp_path, caplog
):
    caplog.set_level(logging.DEBUG)
    detail = f"{PRIVATE_PROMPT}\n{'y' * 2200}diagnostic-end-46"
    cause = ValueError(detail)
    failure = RuntimeError(f"{PRIVATE_TOKEN} tail handler detail")
    script = (
        "import json; print('{\"type\":\"result\"}'); "
        "print('{\"type\":\"native.failed\"}'); "
        f"print(json.dumps({{'type':'native.tail','content':{PRIVATE_TAIL!r}}}))"
    )
    run = Harness(_profile(script)).create_run(RunConfig(mcp_servers=[]))
    tail = []
    tail_seen = asyncio.Event()

    async def handle_tail(event: HarnessEvent) -> None:
        if event.type == "native.failed":
            try:
                raise cause
            except ValueError as error:
                if chain == "cause":
                    raise failure from error
                raise failure
        tail.append(event.raw)
        tail_seen.set()

    run.set_idle_handler(handle_tail)
    try:
        await run.start(
            PRIVATE_PROMPT,
            str(tmp_path),
            credential=HarnessCredential("synthetic", "api_key", PRIVATE_TOKEN),
        )
        events = await asyncio.wait_for(_collect(run), 3)
        await asyncio.wait_for(tail_seen.wait(), 3)
    finally:
        await run.stop()

    assert [event.type for event in events] == ["result"]
    assert tail == [{"type": "native.tail", "content": PRIVATE_TAIL}]
    assert run.protocol_issues == {}
    assert PRIVATE_TOKEN not in caplog.text and detail in caplog.text
    assert "idle event handler failed" in caplog.text and "error_type=RuntimeError" in caplog.text
    assert "Traceback (most recent call last):" in caplog.text
    assert "in handle_tail" in caplog.text and "tail handler detail" in caplog.text
    assert ("direct cause" if chain == "cause" else "During handling") in caplog.text
    assert failure.__context__ is cause and str(cause) == detail
    assert str(failure) == f"{PRIVATE_TOKEN} tail handler detail"


@pytest.mark.parametrize("stage", ["spawn", "retirement"])
async def test_cancelled_waiter_keeps_late_failure_diagnostics_with_the_run(
    stage, tmp_path, monkeypatch, caplog,
):
    caplog.set_level(logging.DEBUG)
    credential = "bare-run-value-46-late-error"
    detail = "late native failure after its caller stopped waiting"
    failure = OSError(errno.EIO, f"{detail}: {credential}")
    entered, release = asyncio.Event(), asyncio.Event()
    profile = _profile("print('{\"type\":\"result\"}', flush=True)")

    if stage == "spawn":
        async def refused(*argv, **kwargs):
            entered.set()
            await release.wait()
            raise failure

        monkeypatch.setattr(asyncio, "create_subprocess_exec", refused)
    else:
        class ClosingObserver:
            def set_event_handler(self, handler):
                pass

            async def drain_observations(self):
                pass

            def observe_stdout(self, obj):
                pass

            def consume_stderr(self, line):
                return False

            async def start(self):
                pass

            def invalidate(self):
                pass

            async def close(self, *, deadline=None):
                entered.set()
                await release.wait()
                raise failure

        profile = replace(profile, activity_observer=lambda *args, **kwargs: ClosingObserver())

    run = Harness(profile).create_run(RunConfig(mcp_servers=[]))
    run.bind_activity(lambda timestamp: None)
    starting = asyncio.create_task(run.start(
        PRIVATE_PROMPT, str(tmp_path),
        credential=HarnessCredential("synthetic", "api_key", credential),
    ))
    try:
        if stage == "spawn":
            await asyncio.wait_for(entered.wait(), 2)
            starting.cancel()
            await asyncio.gather(starting, return_exceptions=True)
        else:
            await asyncio.wait_for(starting, 2)
            await asyncio.wait_for(_collect(run), 2)
            stopping = asyncio.create_task(run.stop())
            await asyncio.wait_for(entered.wait(), 2)
            stopping.cancel()
            await asyncio.gather(stopping, return_exceptions=True)
        release.set()
        if stage == "spawn":
            await asyncio.wait_for(run.stop(), 2)
            assert run.retirement_state == "proven", "A failed original launch has no execution resource to retire."
        else:
            with pytest.raises(OSError) as raised:
                await asyncio.wait_for(run.stop(), 2)
            assert raised.value is failure
        assert credential not in caplog.text
        assert detail in caplog.text and "Traceback (most recent call last):" in caplog.text
        assert credential in str(failure) and failure.errno == errno.EIO
    finally:
        release.set()
        await asyncio.gather(starting, run.stop(), return_exceptions=True)


async def _collect(run) -> list[HarnessEvent]:
    return [event async for event in run.stream()]
