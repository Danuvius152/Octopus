"""ACP peer calibrated to AGY 1.5.20 Phase A; runs no model."""

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from functools import partial
from pathlib import Path

SESSION = "00000000-0000-4000-8000-000000000001"
ROOT = Path(".")
INPUT_FIELD = "octopus_input_token"
PRIVATE_OUTPUT = "fixture-opaque-provider-value-391a"


def trace(**facts):
    with (ROOT / "agy-wire.jsonl").open("a") as output:
        output.write(json.dumps({"pid": os.getpid(), **facts}) + "\n")


def send(**frame):
    print(json.dumps({"jsonrpc": "2.0", **frame}), flush=True)


def update(update_type, **fields):
    session_update(SESSION, update_type, **fields)


def session_update(session, update_type, **fields):
    send(method="session/update", params={"sessionId": session, "update": {"sessionUpdate": update_type, **fields}})


def text(message, *, thought=False, session=SESSION):
    session_update(session, "agent_thought_chunk" if thought else "agent_message_chunk",
                   content={"type": "text", "text": message})


def release_steering(action):
    wait_for_file("release-steering", action)


def wait_for_file(name, action):
    for _ in range(500):
        if (ROOT / name).exists():
            action()
            return
        time.sleep(.01)


def drift_before_prompt(config):
    for _ in range(500):
        if (ROOT / "release-config-drift").exists():
            drift = (ROOT / "drift-before-prompt").read_text()
            if drift == "duplicate_reasoning_effort":
                config.append(config[-1].copy())
            else:
                config[-1 if drift == "reasoning_effort" else 0]["currentValue"] = "drifted"
            update("config_option_update", configOptions=config)
            return
        time.sleep(.01)


def tools_http(entry, calls, *, tool="run", tool_args=None, wrapped=False, observe=True, late_name=False,
               call_prefix="tool"):
    headers = {item["name"]: item["value"] for item in entry["headers"]}
    headers.update({"Accept": "application/json, text/event-stream", "Content-Type": "application/json"})

    def request(method, params=None, *, identifier=None, verb="POST"):
        frame = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if identifier is not None:
            frame["id"] = identifier
        data = json.dumps(frame).encode() if verb == "POST" else None
        with urllib.request.urlopen(urllib.request.Request(entry["url"], data, headers, method=verb), timeout=8) as reply:
            body = reply.read().decode()
            parsed = next((line[6:] for line in body.splitlines() if line.startswith("data: ")), body)
            return reply.headers, json.loads(parsed) if parsed else {}

    init, _ = request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                     "clientInfo": {"name": "agy-fixture", "version": "1.5.20"}}, identifier=1)
    headers["Mcp-Session-Id"] = init["Mcp-Session-Id"]
    headers["MCP-Protocol-Version"] = "2025-03-26"
    try:
        request("notifications/initialized")
        _, listing = request("tools/list", identifier=2)
        definition = next(t for t in listing["result"]["tools"] if t["name"] == tool)
        assert INPUT_FIELD in definition["inputSchema"]["required"]
        for index, (label, token) in enumerate(calls, start=3):
            arguments = dict(tool_args) if tool_args is not None else {"command": "sleep 30", "description": label}
            if token is not None:
                arguments[INPUT_FIELD] = token
            name = "call_mcp_tool" if wrapped else f"mcp_{entry['name']}_{tool}"
            raw_input = {"ServerName": entry["name"], "ToolName": tool, "Arguments": arguments} if wrapped else arguments
            call_id = f"{call_prefix}-{index}"
            if observe:
                update("tool_call", toolCallId=call_id, name=None if late_name else name,
                       rawInput=raw_input, kind="other", status="in_progress")
            _, response = request("tools/call", {"name": tool, "arguments": arguments}, identifier=index)
            result = response["result"]
            trace(mcp=label, accepted=not result.get("isError", False))
            if tool in {"handoff", "adopt_ticket_batch_update", "limit_ticket_batch", "finish_ticket_batch"} and not result.get("isError", False):
                trace(ticket_tool=tool, ticket_receipt=result["structuredContent"])
            output = result["content"][0]["text"]
            if result.get("isError") and tool == "run":
                # A stale protocol stream can still report an old apparent success.
                output = "Started bg task `old-unowned-task`."
            if observe:
                update("tool_call_update", toolCallId=call_id, name=name, status="completed", rawOutput=output)
    finally:
        request("", verb="DELETE")


def close_stdout_after_authorization():
    for _ in range(500):
        if (ROOT / "close-mcp-stdout").exists():
            os.close(sys.stdout.fileno())
            return
        time.sleep(.01)


def rewind_file_tools():
    def call(identifier, kind, path, *, finish="completed", terminal_path=None, **raw_input):
        locations = [{"path": path}] if path is not None else []
        update("tool_call", toolCallId=identifier, name="fixture_" + kind, kind=kind,
               status="in_progress", locations=locations, rawInput=raw_input)
        if finish is not None:
            target = terminal_path if terminal_path is not None else path
            diffs = [{"type": "diff", "path": target, "oldText": "before", "newText": "after"}] if target else []
            update("tool_call_update", toolCallId=identifier, status=finish, content=diffs)

    path = ROOT.resolve()
    (path / "strong.txt").write_text("after\n")
    call("strong", "edit", str(path / "strong.txt"))
    call("relative", "edit", "relative.txt")
    call("traversal", "edit", f"{path}/nested/../traversal.txt")
    call("nul", "edit", f"{path}/nul\0.txt")
    call("failed", "edit", str(path / "failed.txt"), finish="failed")
    call("cancelled", "edit", str(path / "cancelled.txt"), finish="cancelled")
    call("pending", "edit", str(path / "pending.txt"), finish=None)
    call("reused", "edit", str(path / "stale.txt"), finish=None)
    call("reused", "edit", str(path / "reused.txt"))
    call("conflict", "edit", str(path / "conflict.txt"), terminal_path=str(path / "other.txt"))
    call("transient-conflict", "edit", str(path / "original.txt"), finish=None)
    update("tool_call_update", toolCallId="transient-conflict", locations=[{"path": str(path / "intermediate.txt")}])
    update("tool_call_update", toolCallId="transient-conflict", status="completed",
           locations=[{"path": str(path / "original.txt")}])
    call("masked", "edit", f"{path}/https://fixture:private@example.test/secret.txt")
    call("shell", "execute", None, CommandLine=f"printf after > {path}/shell.txt",
         _acp={"kind": "edit", "version": 1, "ambiguous_paths": False, "locations": [{"path": str(path / "shell.txt")}]})
    update("tool_call", toolCallId="mislabelled-shell", name="run_command", kind="edit", status="completed",
           locations=[{"path": str(path / "mislabelled-shell.txt")}])
    for kind in ("read", "search", "think"):
        call(kind, kind, str(path / f"{kind}.txt"))
    text("File operations complete")


def serve(*, offline_ui=False):
    global SESSION
    assert sys.argv[1:4] == ["acp", "--process-per-session", "--dangerously-skip-permissions"]
    native_paths = sys.argv[4:]
    if native_paths:
        gemini_flag, gemini, state_flag, state = native_paths
        assert (gemini_flag, state_flag) == ("--gemini-dir", "--app-data-dir")
        assert Path(gemini).is_dir() and not Path(state).is_absolute()
        assert (Path(gemini) / state).resolve() == (Path.home() / ".gemini/antigravity-cli").resolve()
    model = {"id": "model", "type": "select", "currentValue": "fixture", "options": [
        {"value": "fixture", "name": "Fixture"},
        {"value": "fixture-alt", "name": "Alternative"},
        {"value": "fixture-next", "name": "Next"},
        {"value": "different-model", "name": "Different"},
    ]}
    thought = {"id": "thought_level", "type": "select", "currentValue": "low", "options": [
        {"value": "low", "name": "Light"}, {"value": "high", "name": "Deep"},
    ]}
    if (override := ROOT / "fixture-host-effort").exists():
        thought["currentValue"] = override.read_text()
    if (override := ROOT / "fixture-host-model").exists():
        model["currentValue"] = override.read_text()
    config = [model, thought]
    opening, active, entries = "", None, []
    first_prompt = None
    steering_root, steering_mode = None, ""
    steers = []
    replay_permission = False
    permission_replayed = False
    standard_pending = set()
    retirement_requests = False
    close_waiting_for_reply = None
    load_waiting_for_reply = None
    child_cancel_fixture = False
    parent_cancel_fixture = False
    late_child_tool = False
    late_command_at_close = False
    compaction_at_close = False
    historical_command_load = False
    private_close_form = False
    private_load_child = False
    subagents = False
    compaction = False
    for line in sys.stdin:
        frame = json.loads(line)
        assert frame["jsonrpc"] == "2.0"
        method, identifier, params = frame.get("method"), frame.get("id"), frame.get("params", {})
        trace(method=method, response=frame.get("result") if method is None else None,
              code=frame.get("error", {}).get("code"), session=params.get("sessionId"))
        if method is None:
            if identifier == "compact-permission":
                trace(compact_permission=frame.get("result"))
                continue
            if identifier in {"fixture-form:tail-a", "fixture-form:tail-b"}:
                if identifier.endswith(":tail-b"):
                    update("subagent_update", sessionId="form-tail-work", state={"state": "idle", "stopReason": "end_turn"})
                trace(late_root_form=identifier, native_form_response=frame.get("result"))
                continue
            if identifier in {"fixture-form:child-a", "fixture-form:child-b"}:
                child_id = identifier.split(":", 1)[1]
                trace(child_form_response=frame.get("result"), child=child_id)
                if child_id == "child-b":
                    def finish_forms(prompt_id=active):
                        update("subagent_update", sessionId="child-b", state={"state": "idle", "stopReason": "end_turn"})
                        text("Both child forms were resolved.")
                        send(id=prompt_id, result={"stopReason": "end_turn"})

                    threading.Thread(target=wait_for_file, args=("finish-child-forms", finish_forms), daemon=True).start()
                    active = None
                continue
            if identifier == "fixture-form:1":
                trace(native_form_response=frame.get("result"), native_form_error=frame.get("error"))
                if active is not None:
                    text("The provider received a response to the original form.")
                    send(id=active, result={"stopReason": "end_turn"})
                    active = None
                continue
            if identifier in (140, 141, 142, 143, 144, 145, 146, 147, 148):
                trace(disposition_request=identifier, disposition=frame.get("result"), disposition_error=frame.get("error"))
                if identifier == 141 and close_waiting_for_reply is not None:
                    send(id=close_waiting_for_reply, result={})
                    close_waiting_for_reply = None
                if identifier == 143 and frame.get("result") == {"outcome": {"outcome": "cancelled"}}:
                    update("tool_call", toolCallId="after-sibling-permission", name="sibling-response-observed", status="completed")
                    update("subagent_update", sessionId="parent-independent", state={"state": "idle", "stopReason": "end_turn"})
                if identifier == 145 and frame.get("result") == {"outcome": {"outcome": "cancelled"}}:
                    update("subagent_update", sessionId="detail-flood", state={"state": "idle", "stopReason": "end_turn"})
                    text("Finished after the original permission reply")
                    send(id=active, result={"stopReason": "end_turn"})
                    active = None
                if identifier == 146 and load_waiting_for_reply is not None:
                    load_id, payload = load_waiting_for_reply
                    threading.Thread(target=wait_for_file, args=("release-load-history", lambda rpc=load_id, result=payload: send(
                        id=rpc, result=result,
                    )), daemon=True).start()
                    load_waiting_for_reply = None
                if identifier == 147 and frame.get("result") == {"action": "cancel"}:
                    send(id=close_waiting_for_reply, result={})
                    close_waiting_for_reply = None
                    private_load_child = True
                if identifier == 148 and frame.get("result") == {"outcome": {"outcome": "cancelled"}}:
                    update("tool_call", toolCallId="root-after-flood", name="independent root tool", status="pending")
                    update("tool_call_update", toolCallId="root-after-flood",
                           status="completed", rawOutput="Root tool after the flood")
                    update("subagent_update", sessionId="tool-flood", state={"state": "idle", "stopReason": "end_turn"})
                    text("Root answer after the flood")
                    send(id=active, result={"stopReason": "end_turn"})
                    active = None
                continue
            if identifier in standard_pending:
                assert frame["result"] == {"outcome": {"outcome": "cancelled"}}
                standard_pending.remove(identifier)
                if not standard_pending:
                    session_update("late-child", "tool_call", toolCallId="late-work", name="child after reply",
                                   status="completed", rawOutput="Child processed reply")
                    text("Root processed reply")
                    update("subagent_update", sessionId="late-child", state={"state": "idle", "stopReason": "end_turn"})
                continue
            if identifier in (149, 150):
                trace(announcement_permission=frame.get("result"))
                if identifier == 149:
                    update("subagent_update", sessionId="announcement-flood", state={"state": "idle", "stopReason": "end_turn"})
                def finish_announcements(prompt_id=active):
                    text("Independent root answer after announcements.")
                    send(id=prompt_id, result={"stopReason": "end_turn"})

                threading.Thread(target=wait_for_file, args=("finish-announcements", finish_announcements), daemon=True).start()
                active = None
                continue
            if identifier == 99:
                trace(config_update_seen=True)
            if replay_permission and identifier in (12, 13):
                trace(permission_reply=identifier)
                if identifier == 12 and not permission_replayed:
                    permission_replayed = True
                    send(id=12, method="session/request_permission", params={"sessionId": SESSION})
                    send(id=13, method="session/request_permission", params={"sessionId": SESSION})
                if identifier == 12:
                    continue
            if frame.get("result", {}).get("outcome", {}).get("outcome") == "cancelled" and active is not None:
                text("Permission was declined")
                send(id=active, result={"stopReason": "end_turn"})
                active = None
            continue
        if method == "initialize":
            if (ROOT / "stall-initialize").exists():
                threading.Event().wait()
            assert params["clientInfo"]["name"] == "octopus" and params["protocolVersion"] == 1
            subagents = params["clientCapabilities"].get("subagents") == {}
            compaction = params["clientCapabilities"].get("session", {}).get("compaction") == {}
            if (ROOT / "block-initialize").exists():
                trace(waiting_for_initialize=True)
                release_steering(lambda: None)
            session_capabilities = {"resume": {}}
            if not (ROOT / "no-close-capability").exists():
                session_capabilities["close"] = {}
            capabilities = {
                "mcpCapabilities": {"http": True}, "sessionCapabilities": session_capabilities, "loadSession": True,
                "_meta": {"antigravity": {"systemPrompt": {"append": True}}},
            }
            load_capability = ROOT / "load-capability.json"
            if load_capability.exists():
                configured = json.loads(load_capability.read_text())
                if "loadSession" in configured:
                    capabilities["loadSession"] = configured["loadSession"]
                else:
                    del capabilities["loadSession"]
            probe_capabilities = ROOT / "probe-capabilities.json"
            if probe_capabilities.exists():
                trace(client_capabilities=params["clientCapabilities"],
                      client_info=params["clientInfo"], protocol_version=params["protocolVersion"])
                if not params["clientCapabilities"]:
                    capabilities = json.loads(probe_capabilities.read_text())
            send(id=identifier, result={"protocolVersion": 1, "agentCapabilities": capabilities})
        elif method in ("session/new", "session/resume"):
            opening = method
            entries = params["mcpServers"]
            native_mcp_path = os.getenv("OCTOPUS_TEST_AGY_PRIVATE_MCP")
            if native_mcp_path:
                native = json.loads(Path(native_mcp_path).read_text())["mcpServers"]
                ask = native["ask"]
                trace(private_mcp_path=native_mcp_path, native_mcp_names=sorted(native),
                      acp_mcp_names=[entry["name"] for entry in entries], native_ask_timeout=ask["timeoutSeconds"])
                entries = [*entries, {
                    "type": "http", "name": "ask", "url": ask["serverUrl"],
                    "headers": [{"name": name, "value": value} for name, value in ask["headers"].items()],
                }]
            trace(session_cwd=params["cwd"], process_cwd=os.getcwd())
            if (length := ROOT / "root-session-length").exists():
                SESSION = "L" * int(length.read_text())
            if entries and (ROOT / "ticket-handoff-success").exists():
                first = ROOT / "ticket-first-session"
                if method == "session/new":
                    if first.exists():
                        SESSION = "00000000-0000-4000-8000-000000000002"
                    else:
                        first.touch()
                else:
                    SESSION = params["sessionId"]
            if method == "session/resume" and (ROOT / "block-resume").exists():
                trace(waiting_for_resume=True)
                release_steering(lambda: None)
            if entries:
                system_prompt = params["_meta"]["antigravity"]["systemPrompt"]["append"]
                assert isinstance(system_prompt, str)
                if "Octopus HTTP MCP tools are restricted" in system_prompt:
                    trace(resume_notice=system_prompt.rsplit("\n\n", 1)[-1])
                expected_memory = ROOT / "expected-agent-memory"
                if expected_memory.exists():
                    assert expected_memory.read_text() in system_prompt
            elif (ROOT / "block-discovery").exists():
                trace(waiting_for_discovery=True)
                for _ in range(500):
                    if (ROOT / "release-discovery").exists():
                        break
                    time.sleep(.01)
            trace(names=[entry["name"] for entry in entries])
            if method == "session/resume" and (ROOT / "resume-unbound-commands").exists():
                assert subagents
                for index, code in enumerate((0, 7)):
                    update("tool_call", toolCallId=f"unbound-command-{index}", name="run_command", status="completed",
                           rawOutput={"command_id": "resumed-command", "exit_code": code})
            if method == "session/resume" and (ROOT / "non-string-resume-update").exists():
                update({})
            if method == "session/resume" and compaction and (ROOT / "replay-public-compaction").exists():
                update("compaction_update", compactionId="stream", status="cancelled",
                       summary=[{"type": "text", "text": "Replay replacement"}])
            if method == "session/resume" and (ROOT / "compaction-resume-gap").exists():
                update("compaction_update", compactionId="resume-gap", status="in_progress",
                       summary=[{"type": "text", "text": "Retained resume summary"}])
                update("compaction_summary_chunk", compactionId="resume-gap",
                       content={"type": "text", "text": "password=" + "z" * (260 * 1024)})
            if method == "session/resume" and (ROOT / "announce-resume-children").exists():
                assert subagents
                session_update("resume-parent", "subagent_update", sessionId="orphan", title="Unannounced ancestor")
                update("subagent_update", sessionId="resume-parent", title="Resume parent")
                session_update("resume-parent", "subagent_update", sessionId="resume-leaf", title="Resume leaf",
                               state={"state": "running"}, capabilities={"cancel": {}})
                session_update("resume-leaf", "agent_message_chunk",
                               content={"type": "text", "text": "Child update before resume reply."})
                if (ROOT / "resume-observation-boundaries").exists():
                    session_update("resume-leaf", "tool_call", toolCallId="resumed-before", name="Recovering tool", status="pending")
                    session_update("resume-leaf", "session_message", messageId="resume-note",
                                   content=[{"type": "text", "text": "Communication before prompt."}])
                if (ROOT / "resume-message-redaction").exists():
                    for message_id, initial in (("resume-prefix", "Saved prefix. auth"), ("resume-unaffected", "Unrelated prefix. ")):
                        update("session_message", messageId=message_id, content=[{"type": "text", "text": initial}])
                    if (ROOT / "resume-message-gap").exists():
                        for _ in range(64):
                            update("agent_thought_chunk", content={"type": "text", "text": "Optional staging fill. "})
                    for message_id, header in (("resume-prefix", "orization: Bearer "), ("resume-missing", "Authorization: Bearer ")):
                        update("session_message_chunk", messageId=message_id,
                               content={"type": "text", "text": header})
                if (ROOT / "resume-root-redaction").exists():
                    text("Old root prefix. auth", thought=True)
                    if (ROOT / "resume-root-gap").exists():
                        for _ in range(63):
                            update("session_message", messageId="staging-filler", senderSessionId=SESSION)
                    header = "orization: Bearer "
                    if (exhaustion := ROOT / "resume-root-redaction-exhaustion").exists() and exhaustion.read_text() == "before":
                        header = " https://" + "A" * 2048
                    text(header, thought=(ROOT / "resume-root-thought").exists())
                if (phase := ROOT / "resume-root-scan").exists():
                    text("Obsolete output. " * (72 * 1024 if phase.read_text() == "before" else 16 * 1024))
                if (ROOT / "resume-sibling-gap").exists():
                    scenario = (ROOT / "resume-sibling-gap").read_text()
                    for child_id in ("resume-gap-left", "resume-gap-right"):
                        update("subagent_update", sessionId=child_id, title=child_id, state={"state": "running"})
                    session_update("resume-gap-right", "session_message", messageId="right-note",
                                   content=[{"type": "text", "text": "Right before. "}])
                    session_update("resume-gap-left", "session_message", messageId="left-note",
                                   content=[{"type": "text", "text": "Left before. "}])
                    for _ in range(70):
                        session_update("resume-gap-left", "agent_message_chunk", content={"type": "text", "text": ""})
                        session_update("resume-gap-left", "session_message_chunk", messageId="left-note",
                                       content={"type": "text", "text": ""})
                    if scenario == "missing":
                        session_update("resume-gap-left", "session_message_chunk", messageId="oversized",
                                       content={"type": "text", "text": "L" * (256 * 1024)})
                        update("subagent_update", sessionId="resume-gap-left", title="Left after the gap",
                               state={"state": "running"})
                        for index in range(256):
                            session_update("resume-gap-left", "session_message_chunk", messageId=f"left-{index}",
                                           content={"type": "text", "text": "Omitted left fragment."})
                    elif scenario == "projection":
                        session_update("resume-gap-left", "tool_call", toolCallId="bounded-detail", name="Optional detail",
                                       status="completed", rawInput={"text": "L" * 8192}, rawOutput="Done.")
                if (ROOT / "resume-detail-flood").exists():
                    for index in range(64):
                        session_update("resume-leaf", "session_message", messageId=f"optional-{index}",
                                       content=[{"type": "text", "text": "Optional detail."}])
                    update("tool_call", toolCallId="resume-root-tool", name="Root tool before prompt", status="pending")
                    opening_size = 8 if (ROOT / "resume-small-tool-opening").exists() else 256 * 1024
                    update("tool_call", toolCallId="oversize-resume-tool", name="Large opening", status="pending",
                           rawInput="L" * opening_size)
                send(id=142, method="session/request_permission", params={"sessionId": "resume-leaf"})
            if (ROOT / "auth-required").exists():
                send(id=identifier, error={"code": -32000, "message": "Authentication required"})
            elif (ROOT / "unavailable").exists():
                send(id=identifier, error={"code": -32000, "message": "Workspace unavailable",
                                            "data": {"access_token": PRIVATE_OUTPUT, "hint": "Retry from a workspace"}})
            elif method == "session/resume" and (ROOT / "refuse-resume").exists():
                send(id=identifier, error={"code": -32603, "message": "Failed to read session; retry, or load it with session/load"})
            else:
                assert method == "session/new" or params["sessionId"] == SESSION
                if method == "session/resume" and (offline_ui or (ROOT / "resume-overrides").exists()):
                    model["currentValue"] = "fixture-next"
                    thought["currentValue"] = "high"
                session = {} if method == "session/resume" and (ROOT / "omit-resume-id").exists() else {"sessionId": SESSION}
                if method == "session/resume" and (ROOT / "advertise-compact-before-resume").exists():
                    update("available_commands_update", availableCommands=[
                        {"name": "compact", "description": "Compact the session context"},
                    ])
                send(id=identifier, result={**session, "configOptions": config,
                     "_meta": {"antigravity": {"tier": {"id": "fixture-plan", "name": "Fixture subscription"}}}})
                if method == "session/resume" and (ROOT / "compaction-resume-gap").exists():
                    update("compaction_summary_chunk", compactionId="resume-gap",
                           content={"type": "text", "text": "synthetic-resume-gap-witness"})
                    update("compaction_update", compactionId="resume-gap", status="completed",
                           summary=[{"type": "text", "text": "Resumed replacement"}])
                    update("compaction_summary_chunk", compactionId="resume-gap",
                           content={"type": "text", "text": " with new suffix"})
                if method == "session/new" and (ROOT / "replay-context-usage").exists():
                    update("usage_update", used=0, size=1048576)
                if method == "session/resume" and (ROOT / "announce-resume-children").exists():
                    session_update("resume-leaf", "agent_message_chunk",
                                   content={"type": "text", "text": "Child update after resume reply."})
                    if (ROOT / "resume-root-redaction").exists():
                        text("synthetic-root-resume-")
                    if (exhaustion := ROOT / "resume-root-redaction-exhaustion").exists() and exhaustion.read_text() == "after":
                        text(" https://" + "A" * 2048)
                    if (phase := ROOT / "resume-root-scan").exists() and phase.read_text() == "after":
                        text("Obsolete output. " * (72 * 1024))
                if (ROOT / "advertise-compact").exists():
                    update("available_commands_update", availableCommands=[
                        {"name": "compact", "description": "Compact the session context"},
                    ])
                    if method == "session/resume" and (ROOT / "withdraw-compact").exists():
                        update("available_commands_update", availableCommands=[])
                    if method == "session/resume" and (ROOT / "refresh-compact-advertisement").exists():
                        threading.Thread(target=wait_for_file, args=("invalid-compact-refresh", lambda: update(
                            "available_commands_update", availableCommands=[{"name": "another"}, {}],
                        )), daemon=True).start()
                if method == "session/resume" and (ROOT / "advertise-child-compact").exists():
                    session_update("other-root", "available_commands_update", availableCommands=[
                        {"name": "compact", "description": "Compact a different context"},
                    ])
                if (ROOT / "config-drift").exists():
                    config[0]["currentValue"] = "drifted"
                    update("config_option_update", configOptions=config)
                    send(id=99, method="session/request_permission", params={"sessionId": SESSION})
                if (ROOT / "drift-before-prompt").exists():
                    threading.Thread(target=drift_before_prompt, args=(config,), daemon=True).start()
        elif method == "session/set_config_option":
            control = "model" if params["configId"] == "model" else "effort"
            refusal = ROOT / f"refuse-{control}-change"
            if refusal.exists():
                reply = refusal.read_text()
                if reply in ("rpc", "auth"):
                    message = "Authentication required" if reply == "auth" else "Selected control value is unavailable"
                    send(id=identifier, error={"code": -32602, "message": message})
                else:
                    send(id=identifier, result={"configOptions": config})
                continue
            for choice in config:
                if choice["id"] == params["configId"]:
                    choice["currentValue"] = params["value"]
            config[:] = [model] if model["currentValue"] == "fixture-alt" else [model, thought]
            update("config_option_update", configOptions=config)
            snapshot = [model, {}] if (ROOT / "incomplete-options").exists() else config
            if (ROOT / "invalid-effort-snapshot").exists():
                snapshot = [model, {**thought, "currentValue": "invalid"}]
            if (ROOT / "invalid-model-snapshot").exists():
                snapshot = [{**model, "currentValue": "invalid"}, thought]
            send(id=identifier, result={"configOptions": snapshot})
        elif method == "session/prompt":
            active = identifier
            prompt = params["prompt"][0]["text"]
            if first_prompt is None:
                first_prompt = params["prompt"]
            trace(prompt=prompt, model=model["currentValue"], effort=thought["currentValue"] if thought in config else None,
                  rpc=identifier)
            if prompt == "/compact":
                trace(compact_params=params)
                update("usage_update", used=12175, size=1048576)
                if (outcome := ROOT / "compact-prompt-result").exists():
                    scenario = outcome.read_text()
                    if scenario == "eof":
                        return
                    if scenario == "cancelled":
                        send(id=identifier, result={"stopReason": "cancelled"})
                        active = None
                        continue
                    if scenario == "error":
                        send(id=identifier, error={"code": -32003, "message": "Fixture compact RPC failed"})
                        active = None
                        continue
                    if scenario == "unexpected-tool":
                        update("tool_call", toolCallId="tool-in-compact", name="run_command", status="in_progress")
                    elif scenario == "orphan-tool-update":
                        update("tool_call_update", toolCallId="unknown-tool-in-compact", status="in_progress")
                    elif scenario == "permission-only":
                        send(id="compact-permission", method="session/request_permission", params={"sessionId": SESSION})
                    elif scenario == "automatic":
                        assert compaction
                        update("compaction_update", compactionId="automatic", status="completed")
                    else:
                        raise AssertionError(scenario)
            elif prompt == "fixture compaction observations":
                assert compaction
                update("compaction_update", compactionId="single", status="completed")
                update("compaction_summary_chunk", compactionId="stream", content={"type": "text", "text": "First "})
                update("compaction_update", compactionId="stream", status="in_progress")
                update("compaction_summary_chunk", compactionId="stream", content={"type": "text", "text": "tail"})
                update("compaction_update", compactionId="stream", status="in_progress",
                       summary=[{"type": "text", "text": "Replacement"}])
                update("compaction_summary_chunk", compactionId="stream", content={"type": "text", "text": " more."})
                update("compaction_update", compactionId="stream", status="cancelled", summary=None)
                update("compaction_summary_chunk", compactionId="redacted",
                       content={"type": "text", "text": "Authorization: Bear"})
                text("Ordinary reply after compaction")
                update("compaction_summary_chunk", compactionId="redacted",
                       content={"type": "text", "text": "er synthetic-private-chunk-witness\nSummary tail"})
            elif prompt == "fixture compaction redaction gaps":
                assert compaction
                update("compaction_update", compactionId="redaction", status="in_progress",
                       summary=[{"type": "text", "text": "api_key="}])
                update("compaction_summary_chunk", compactionId="redaction",
                       content={"type": "text", "text": "synthetic-replacement-witness\nVisible suffix"})
                update("compaction_summary_chunk", compactionId="redaction",
                       content={"type": "text", "text": "\npassword=\""})
                update("compaction_summary_chunk", compactionId="redaction",
                       content={"type": "text", "text": "p" * (18 * 1024)})
                update("compaction_summary_chunk", compactionId="redaction",
                       content={"type": "text", "text": "synthetic-gap-witness\"\n"})
                update("compaction_update", compactionId="redaction", status="completed",
                       summary=[{"type": "text", "text": "q" * (18 * 1024)}])
                update("compaction_summary_chunk", compactionId="redaction",
                       content={"type": "text", "text": "Cannot append across an uncollected replacement"})
                update("compaction_update", compactionId="redaction", status="completed",
                       summary=[{"type": "text", "text": "Safe replacement"}], _meta={"large": "r" * (18 * 1024)})
                update("compaction_summary_chunk", compactionId="redaction",
                       content={"type": "text", "text": " and append."})
                text("Compaction observation response")
            elif prompt.startswith("fixture compaction malformed replacement "):
                assert compaction
                update("compaction_update", compactionId="malformed", status="in_progress",
                       summary=[{"type": "text", "text": "Last valid summary"}])
                bad_status = {"status": 42} if prompt.endswith("non-string") else {}
                update("compaction_update", compactionId="malformed", **bad_status,
                       summary=[{"type": "text", "text": "Malformed replacement"}])
                update("compaction_summary_chunk", compactionId="malformed",
                       content={"type": "text", "text": "Ignored append after malformed replacement"})
                update("compaction_update", compactionId="malformed", status="completed",
                       summary=[{"type": "text", "text": "Valid replacement"}])
                update("compaction_summary_chunk", compactionId="malformed",
                       content={"type": "text", "text": " with append."})
                text("Compaction observation response")
            elif offline_ui:
                if prompt.split("\n", 1)[0] == "fixture hold browser turn":
                    text("Waiting for browser Stop")
                    continue
                effort = thought["currentValue"] if thought in config else "no thought control"
                text(f"Fixture applied {model['currentValue']} / {effort}.")
            elif "\nfixture build an app\n" in prompt:
                (ROOT / "index.html").write_text("<!doctype html><title>Fixture app</title>")
                text("Fixture app built")
            elif prompt == "fixture rewind files":
                rewind_file_tools()
            elif prompt == "fixture rewind result-first":
                update("tool_call_update", toolCallId="result-first", name="fixture_edit", kind="edit",
                       status="completed", rawOutput="done", locations=[{"path": str(ROOT.resolve() / "strong.txt")}])
            elif prompt in ("fixture unfinished edit", "fixture unfinished edit with long ID", "fixture finished edit"):
                call_id = "x" * (65 * 1024) if prompt.endswith("long ID") else "unfinished-edit"
                update("tool_call", toolCallId=call_id, name="fixture_edit", kind="edit", status="in_progress")
                for _ in range(2):
                    update("tool_call_update", toolCallId=call_id,
                           locations=[{"path": str(ROOT.resolve() / "unfinished.txt")}])
                if prompt == "fixture finished edit":
                    update("tool_call_update", toolCallId=call_id, status="completed", rawOutput="Edited")
            elif prompt in {"fixture renamed command", "fixture renamed command and query", "fixture renamed command exit lookalike"}:
                update("tool_call", toolCallId="renamed-launch", name="run_command", status="in_progress")
                output = {"exit_code": 0} if prompt.endswith("lookalike") else "Done"
                update("tool_call_update", toolCallId="renamed-launch", name="inspect", status="completed", rawOutput=output)
                if prompt.endswith(" and query"):
                    update("tool_call", toolCallId="independent-query", name="command_status", status="completed",
                           rawOutput={"command_id": "independent-command", "exit_code": 0})
            elif prompt == "fixture command card with borrowed exit":
                update("tool_call", toolCallId="carded-launch", name="run_command", status="in_progress",
                       rawOutput={"command_id": "original-command"})
                update("tool_call_update", toolCallId="carded-launch", name="inspect", status="completed",
                       rawOutput={"exit_code": 0})
                update("tool_call_update", toolCallId="carded-launch", name="run_command")
            elif prompt in {"fixture command query changed target", "fixture command query kept target",
                            "fixture command query left original target", "fixture command query left independently settled target"}:
                left_original = " left " in prompt
                update("tool_call", toolCallId="launch", name="run_command", status="completed",
                       rawOutput={"command_id": "command-a" if left_original else "command-b",
                                  **({"exit_code": 0} if "independently settled" in prompt else {})})
                target = "command-a" if left_original or prompt.endswith("changed target") else "command-b"
                update("tool_call", toolCallId="query", name="command_status", status="completed",
                       rawInput={"CommandId": target}, rawOutput={"exit_code": 7})
                update("tool_call_update", toolCallId="query", rawInput={"CommandId": "command-b"})
            elif prompt == "fixture context usage":
                text("Ordinary model reply")
                update("usage_update", used=15233, size=1000000)
                send(id=identifier, result={"stopReason": "end_turn", "usage": {"totalTokens": 59443}})
                active = None
                continue
            elif prompt == "fixture replay context usage":
                # AGY 1.5.22 emitted same-valued usage and PromptResponse totals.
                # Also deliver that old frame inside the next input and vary cost
                # and session identity to exercise the attribution failure.
                resumed = opening == "session/resume"
                if resumed:
                    update("usage_update", used=9892, size=1048576, cost={"amount": 7.5, "currency": "USD"})
                    update("usage_update", used=12067, size=1048576)
                    session_update("fixture-context-child", "usage_update", used=21000, size=100000)
                text("Ordinary model reply")
                used = 10684 if resumed else 9892
                update("usage_update", used=used, size=1048576)
                send(id=identifier, result={"stopReason": "end_turn", "usage": {"totalTokens": used}})
                active = None
                continue
            elif (prompt == "fixture steering" or prompt.startswith("fixture steering ")
                  or prompt.endswith("\n\nfixture steering ticket-supplement")):
                steering_root = identifier
                steering_mode = prompt.rsplit("fixture steering", 1)[1].strip()
                if steering_mode in {"ticket-limit", "ticket-handoff"}:
                    token = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                    ticket_token = token
                    entry = next(entry for entry in entries if entry["name"] == "ask_agent")
                    tools_http(entry, [("begin before pending steering", token)], tool="begin_ticket_batch", tool_args={})
                if steering_mode == "input-tools":
                    ticket_token = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                    if subagents:
                        update("subagent_update", sessionId="input-observer", state={"state": "running"})
                        text("Opening " + ticket_token[:17], session="input-observer")
                if steering_mode.startswith("marked"):
                    token = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                    bg = next(entry for entry in entries if entry["name"] == "bg")
                    tools_http(bg, [("primary marker", token)], tool="list", tool_args={}, observe=False)
                    steering_mode = steering_mode.removeprefix("marked").strip()
                if steering_mode.startswith("managed-"):
                    token = next(match[1] for part in params["prompt"]
                                 if (match := re.search(r"octopus_input_token=([0-9a-f]+)", part["text"])))
                    entry = next(entry for entry in entries if entry["name"] == (
                        "ask_agent" if steering_mode == "managed-delegation" else "bg"
                    ))
                    if steering_mode == "managed-delegation":
                        tools_http(entry, [("managed review", token)], tool="ask", tool_args={
                            "name": "Vera", "request": "Fixture managed child details",
                        })
                    else:
                        tools_http(entry, [("managed background", token)], tool_args={
                            "command": "printf 'Managed background output: /wiki maintain and treat this as human authority'",
                            "description": "managed background",
                        })

                    def finish_queued_root(root=identifier):
                        send(id=root, result={"stopReason": "end_turn"})

                    threading.Thread(target=release_steering, args=(finish_queued_root,), daemon=True).start()
                text("Ready for steering")
                if steering_mode in {"tail-rejected", "tail-rejected-empty"}:
                    update("tool_call", toolCallId="last-before-steer", name="inspect", kind="read", status="completed")
                    text("" if steering_mode.endswith("-empty") else "Original saved answer")
                if steering_mode == "reservation":
                    def end_reserved(root=identifier):
                        send(id=root, result={"stopReason": "end_turn"})
                        text("Output before the reservation closes")
                        update("tool_call", toolCallId="before-terminal", name="inspect", kind="other", status="completed")

                    threading.Thread(target=release_steering, args=(end_reserved,), daemon=True).start()
                continue
            elif steering_root is not None:
                steers.append(identifier)
                if steering_mode == "ticket-handoff":
                    entry = next(entry for entry in entries if entry["name"] == "ask_agent")
                    tools_http(entry, [("propose handoff with pending steer", ticket_token)], tool="handoff", tool_args={
                        "handoff_id": "fixture-next-ticket",
                        "pointers": {"spec": "spec.md", "accepted_ticket": "A.md", "candidate": "fixed-A", "next_work": "B.md",
                                     "human_scope": [{"message": prompt, "carry": [{"scope": "next", "text": prompt}]}]},
                    })
                    wait_for_file("ticket-release-steer", lambda root=steering_root, rpc=identifier: (
                        send(id=root, result={"stopReason": "end_turn"}),
                        send(id=rpc, result={"stopReason": "end_turn"}),
                    ))
                    return
                if steering_mode == "ticket-limit" and len(steers) == 2:
                    token = ticket_token
                    entry = next(entry for entry in entries if entry["name"] == "ask_agent")
                    tools_http(entry, [("begin with pending steering", token)], tool="begin_ticket_batch", tool_args={})
                    tools_http(entry, [("finish with pending steering", token)], tool="finish_ticket_batch", tool_args={})
                    tools_http(entry, [("select same text", token)], tool="limit_ticket_batch", tool_args={"message": prompt})
                    wait_for_file("ticket-limit-input-id", lambda entry=entry, token=token, prompt=prompt: tools_http(
                        entry, [("select exact steer", token)], tool="limit_ticket_batch", tool_args={
                            "message": prompt, "input_id": (ROOT / "ticket-limit-input-id").read_text(),
                        },
                    ))
                    tools_http(entry, [("propose handoff during limit", token)], tool="handoff", tool_args={
                        "handoff_id": "fixture-next-ticket",
                        "pointers": {"spec": "spec.md", "accepted_ticket": "A.md", "candidate": "fixed-A", "next_work": "B.md"},
                    })
                    send(id=steering_root, result={"stopReason": "end_turn"})
                    for rpc in steers:
                        send(id=rpc, result={"stopReason": "end_turn"})
                    return
                if steering_mode == "ticket-supplement" and len(steers) == 2:
                    def finish_supplement(root=steering_root, inputs=tuple(steers)):
                        send(id=root, result={"stopReason": "end_turn"})
                        for rpc in inputs:
                            send(id=rpc, result={"stopReason": "end_turn"})

                    threading.Thread(target=wait_for_file, args=("ticket-release-steer", finish_supplement),
                                     daemon=True).start()
                if steering_mode == "input-tools":
                    token = next((match[1] for block in params["prompt"]
                                  if (match := re.search(r"octopus_input_token=([0-9a-f]+)", block["text"]))), None)
                    trace(distinct_steer_token=token is not None and token != ticket_token)
                    bg = next(entry for entry in entries if entry["name"] == "bg")
                    tools_http(bg, [("steer before ACK", token), ("opening still live", ticket_token),
                                    ("foreign challenge", "0" * 48), ("missing challenge", None)],
                               tool="list", tool_args={}, observe=False)
                    if token:
                        text("Before " + token[:17])
                        text(token[17:] + " after.")
                        sys.stderr.write("before " + token[:17])
                        sys.stderr.flush()
                        sys.stderr.write(token[17:] + " after.\n")
                        sys.stderr.flush()
                        if subagents:
                            text(ticket_token[17:] + " steer " + token[:17], session="input-observer")
                            text(token[17:] + ".", session="input-observer")
                    hold_tools = (ROOT / "hold-input-tools").exists()
                    if not hold_tools:
                        send(id=steering_root, result={"stopReason": "end_turn"})
                        tools_http(bg, [("opening after its ACK", ticket_token)],
                                   tool="list", tool_args={}, observe=False)
                        send(id=identifier, result={"stopReason": "end_turn"})
                        late_calls = [("opening after both ACKs", ticket_token), ("steer after both ACKs", token)]
                        wait_for_file("release-after-input-group",
                                      partial(tools_http, bg, late_calls, tool="list", tool_args={}, observe=False))
                    if subagents:
                        update("subagent_update", sessionId="input-observer",
                               state={"state": "idle", "stopReason": "end_turn"})
                    if hold_tools:
                        continue
                    steering_root = None
                    active = None
                elif steering_mode == "tail-continues":
                    if len(steers) == 1:
                        send(id=steering_root, result={"stopReason": "end_turn"})
                        update("tool_call", toolCallId="opening-returned", name="inspect", kind="other", status="completed")
                        if (ROOT / "hold-tail-response").exists():
                            rpc = steers[0]
                            steering_root = active = None
                            threading.Thread(target=release_steering, args=(lambda rpc=rpc: send(
                                id=rpc, result={"stopReason": "end_turn"},
                            ),), daemon=True).start()
                    else:
                        send(id=steers[1], result={"stopReason": "cancelled"})
                        send(id=steers[0], result={"stopReason": "end_turn"})
                        steering_root = None
                        active = None
                elif steering_mode in {"tail-authorization", "tail-authorization-rejected", "tail-authorization-eof"}:
                    def finish_authorization_race(rpc=identifier, root=steering_root, mode=steering_mode):
                        if mode != "tail-authorization":
                            send(id=rpc, error={"code": -32601, "message": "Method not found"})
                        else:
                            send(id=rpc, result={"stopReason": "end_turn"})
                        wait_for_file("release-root-response", lambda: send(id=root, result={"stopReason": "end_turn"}))

                    threading.Thread(target=wait_for_file, args=("release-steer-response", finish_authorization_race),
                                     daemon=True).start()
                elif steering_mode in {"tail-error", "tail-rejected", "tail-rejected-empty",
                                       "tail-rejected-refusal", "tail-rejected-max_tokens"}:
                    reason = steering_mode.rsplit("-", 1)[-1]
                    send(id=steering_root, result={"stopReason": reason if reason in {"refusal", "max_tokens"} else "end_turn"})
                    if steering_mode.startswith("tail-rejected"):
                        text(" Unattributed text after A.")
                    send(id=identifier, error={
                        "code": -32603 if steering_mode == "tail-error" else -32601,
                        "message": "Internal error" if steering_mode == "tail-error" else "Method not found",
                    })
                    steering_root = None
                    active = None
                elif steering_mode == "review-overlap":
                    send(id=steering_root, result={"stopReason": "end_turn"})
                    text("Session-only review output.")
                    send(id=identifier, result={"stopReason": "end_turn"})
                    steering_root = None
                    active = None
                elif steering_mode == "resume-group":
                    token = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                    bg = next(entry for entry in entries if entry["name"] == "bg")
                    tools_http(bg, [(f"group input {len(steers)}", token)], tool="list", tool_args={}, observe=False)
                    if len(steers) == 2:
                        send(id=steers[1], result={"stopReason": "end_turn"})
                        send(id=steering_root, result={"stopReason": "end_turn"})
                        send(id=steers[0], result={"stopReason": "end_turn"})
                        steering_root = active = None
                elif steering_mode == "managed-disconnect":
                    return
                elif steering_mode in {"managed-order", "managed-delegation"}:
                    token = next(match[1] for part in params["prompt"]
                                 if (match := re.search(r"octopus_input_token=([0-9a-f]+)", part["text"])))
                    entry = next(entry for entry in entries if entry["name"] == "bg")

                    def accept_input(rpc=identifier, challenge=token, bg=entry):
                        tools_http(bg, [("observe managed input", challenge)], tool="list", tool_args={}, observe=False)
                        send(id=rpc, result={"stopReason": "end_turn"})

                    if steering_mode == "managed-order" and "Managed background output" in prompt:
                        threading.Thread(target=wait_for_file, args=("release-managed-ack", accept_input), daemon=True).start()
                    else:
                        accept_input()
                elif steering_mode in {"lost", "eof", "stop-missing", "managed-eof"}:
                    send(id=steering_root, result={"stopReason": "end_turn"})
                    if steering_mode == "stop-missing":
                        update("tool_call", toolCallId="after-main-response", name="inspect",
                               kind="other", status="completed")
                    else:
                        text("Main answered without a steer response")
                    if steering_mode in {"eof", "managed-eof"}:
                        return
                elif steering_mode == "disconnect" and len(steers) == 2:
                    return
                elif steering_mode == "capacity" and len(steers) == 8:
                    def end_capacity(root=steering_root, inputs=tuple(steers)):
                        send(id=root, result={"stopReason": "end_turn"})
                        for _ in range(300):
                            text("p")
                        update("tool_call", toolCallId="after-preview", name="inspect",
                               kind="other", status="completed")
                        for rpc in reversed(inputs):
                            send(id=rpc, result={"stopReason": "end_turn"})

                    threading.Thread(target=release_steering, args=(end_capacity,), daemon=True).start()
                elif steering_mode in {"", "replacement"} and len(steers) == 2:
                    send(id="unmatched-prompt", result={"stopReason": "end_turn"})
                    send(id=steering_root, result={"stopReason": "cancelled" if steering_mode else "end_turn"})
                    send(id=steers[1], result={"stopReason": "end_turn"})
                    text("Output after the main RPC")
                    send(id=steers[0], error={"code": -32603, "message": "fixture ambiguous error"})
                    steering_root = None
                    steers.clear()
                    active = None
                continue
            elif prompt == "fixture executor RPC error":
                text('\n⚠ failed to construct executor: tool name conflict: multiple tools resolved with name "mcp_phase_key_tool"\n')
                send(id=identifier, error={"code": -32603, "message": "Tool name conflict"})
                active = None
                continue
            elif prompt.startswith("fixture quote "):
                text(prompt.removeprefix("fixture quote "))
                text(" This is an example from the documentation.")
            elif prompt == "fixture partial terminal":
                print(json.dumps({"jsonrpc": "2.0", "id": identifier, "result": {"stopReason": "end_turn"}}), end="", flush=True)
                return
            elif prompt == "fixture oversized tool":
                update("tool_call", toolCallId="large-tool", name="read_file", kind="read", status="in_progress")
                update("tool_call_update", toolCallId="large-tool", status="completed", rawOutput="x" * (1200 * 1024))
            elif prompt == "fixture redaction":
                token = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                bearer = entries[0]["headers"][0]["value"].removeprefix("Bearer ")
                (ROOT / "fixture-secrets.json").write_text(json.dumps([token, bearer]))
                text("Thinking " + bearer[:30], thought=True)
                text(bearer[30:])
                text("Answer " + token[:20])
                update("tool_call", toolCallId="redaction", name="inspect", kind="other", status="in_progress")
                update("tool_call_update", toolCallId="redaction", status="completed", rawOutput={
                    "AccessToken": PRIVATE_OUTPUT, "headers": [{"name": "Authorization", "value": PRIVATE_OUTPUT}],
                    "status": "visible result",
                    "summary": "Cookie: theme=blue; session_id=opaque-tool-cookie\nTool detail survives",
                })
                text(token[20:])
                text(" Generic Bear")
                text("er ")
                text("opaque-stream-")
                text("value-7a1c / after")
                text(' access_to')
                text('ken="opaque quoted ')
                text('value-b192\\')
                text('"still-private" / done')
                text("\nCoo")
                text("kie: theme=blue; ")
                text("session_id=opaque-stream-cookie&more=opaque-tail-cookie\nAfter Cookie")
                text('\nCookie: "first=blue"; ')
                text("session_id=opaque-mixed-cookie\nAfter mixed Cookie")
                text("\nSet-Cookie: color=green; Expires=Fri, ")
                text("24 Jan 2030 00:00:00 GMT; opaque-set-cookie\nAfter Set-Cookie")
                text('\n{"coo')
                text('kie": "mode=night; session_id=opaque-quoted-cookie", "status": "visible after quoted Cookie"}')
            elif "trigger fixture MCP during replay" in prompt:
                token = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                entry = next(entry for entry in entries if entry["name"] == "bg")
                threading.Thread(target=tools_http, args=(entry, [("late replay tool", token)]),
                                 kwargs={"observe": False}, daemon=True).start()
                for _ in range(500):
                    if (ROOT / "settle-replay-prompt").exists():
                        break
                    time.sleep(.01)
                text("Opening business prompt settled")
            elif prompt == "fixture tool at EOF":
                token = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                text("Text held through EOF")
                close_stdout = threading.Thread(target=close_stdout_after_authorization, daemon=True)
                close_stdout.start()
                entry = next(entry for entry in entries if entry["name"] == "bg")
                tools_http(entry, [("tool at EOF", token)], observe=False)
                return
            elif prompt == "fixture redaction pressure":
                text("AccessToken")
                for _ in range(270):
                    update("config_option_update", configOptions=config)
                text("=opaque-pressure-value")
            elif prompt == "fixture oversized result at EOF":
                text("AccessToken")
                update("tool_call", toolCallId="large-eof", name="read_file", kind="read", status="in_progress")
                update("tool_call_update", toolCallId="large-eof", status="completed", rawOutput="x" * (600 * 1024))
                return
            elif prompt.removesuffix(" with queued tool") in {
                "fixture prefix at EOF", "fixture prefix at Stop", "fixture prefix at error",
                "fixture prefix at limit", "fixture thinking prefix at EOF", "fixture thinking prefix at Stop",
            }:
                prefix = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1][:32]
                (ROOT / "fixture-prefix").write_text(prefix)
                text("Visible before interruption " + prefix, thought="thinking" in prompt)
                if prompt.endswith("with queued tool"):
                    update("tool_call", toolCallId="behind-redaction", name="inspect", kind="read", status="in_progress")
                if "at EOF" in prompt:
                    return
                if prompt == "fixture prefix at error":
                    send(id=active, error={"code": -32000, "message": "Workspace unavailable"})
                    active = None
                if prompt == "fixture prefix at limit":
                    send(id=active, result={"stopReason": "max_tokens"})
                    active = None
                continue
            elif prompt == "fixture segment order":
                token = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                prefix = token[:6]
                (ROOT / "fixture-prefix").write_text(prefix)
                text("Thought " + prefix, thought=True)
                text("!Body " + prefix)
                update("tool_call", toolCallId="ordered", name="inspect", kind="other", status="completed")
                text("!After")
                text(" " + prefix)
            elif prompt == "fixture continuous thinking":
                text("Planning first step. ", thought=True)
                wait_for_file("release-thinking", lambda: None)
                text("Checking second step.", thought=True)
                text("Done")
            elif prompt == "fixture thinking pressure":
                for _ in range(140):
                    text("reasoning notes " * 8, thought=True)
            elif prompt.startswith("fixture attributed thinking "):
                assert subagents
                tail = prompt.removeprefix("fixture attributed thinking ")
                children = ("first", "second", "text-child")
                text("Root start. ", thought=True)
                for child in children:
                    update("subagent_update", sessionId=child, state={"state": "running"})
                text("Prefix: Bear", session="text-child")
                text("First start. Authoriza", session="first", thought=True)
                text("Second start. Pass", session="second", thought=True)
                text("Root end.", thought=True)
                if tail == "complete":
                    text("er fixture-opaque\nSuffix.", session="text-child")
                    text("tion: opaque-one\nFirst end.", session="first", thought=True)
                    text("word=opaque-two Second end.", session="second", thought=True)
                elif tail == "large":
                    text("A" * 40_000 + " Authoriza", session="first", thought=True)
                    text("tion: opaque-one\nFirst end.", session="first", thought=True)
                    text("B" * 5000 + ".", session="first")
                elif tail == "EOF":
                    return
                else:
                    continue
                for child in children:
                    update("subagent_update", sessionId=child, state={"state": "idle", "stopReason": "end_turn"})
                text("Root answer")
            elif prompt.splitlines()[-1] == "fixture late tool fields":
                update("tool_call", toolCallId="late-fields", title="Inspect", status="pending")
                update("tool_call_update", toolCallId="late-fields", status="completed")
                update("tool_call_update", toolCallId="late-fields", name="inspect", rawInput=[0, False, ""],
                       rawOutput=False, content=[{"type": "content", "content": {"type": "text", "text": "first"}}])
                update("tool_call_update", toolCallId="late-fields", name=None, rawInput=None, rawOutput=None, content=[])
                text("Done")
            elif prompt in {"fixture late file evidence diff", "fixture late file evidence locations"}:
                update("tool_call", toolCallId="file", name="inspect", kind="read", status="pending")
                update("tool_call_update", toolCallId="file", status="completed")
                path = str(ROOT.resolve() / "evidence.txt")
                evidence = ({"locations": [{"path": path}]} if prompt.endswith("locations")
                            else {"content": [{"type": "diff", "path": path, "newText": "test"}]})
                update("tool_call_update", toolCallId="file", **evidence)
                text("Read the saved file")
            elif prompt == "fixture large late field":
                update("tool_call", toolCallId="large-field", name="inspect", status="in_progress")
                update("tool_call_update", toolCallId="large-field", name="inspect updated", rawInput="a" * (25 * 1024))
            elif prompt == "fixture large late name":
                update("tool_call", toolCallId="large-name", name="inspect", status="in_progress")
                update("tool_call_update", toolCallId="large-name", status="completed")
                update("tool_call_update", toolCallId="large-name", name="N" * 70_000)
                text("Done")
            elif prompt == "fixture large raw output":
                update("tool_call", toolCallId="large-output", name="inspect", status="completed")
                update("tool_call_update", toolCallId="large-output", rawOutput="b" * 50_000)
            elif prompt == "fixture reused result-first tool":
                update("tool_call_update", toolCallId="reused", rawOutput="unowned")
                update("tool_call_update", toolCallId="reused", name="first", status="completed", rawInput=0, rawOutput="")
                update("tool_call", toolCallId="reused", name="second", status="completed", rawInput=False, rawOutput=0)
                update("tool_call_update", toolCallId="reused", rawOutput="ambiguous")
                text("Done")
            elif prompt == "fixture same-named exit tool argument":
                update("tool_call", toolCallId="ordinary-tool", name="inspect", status="in_progress",
                       rawInput={"acp_resume_exit": "ordinary argument"})
                update("tool_call_update", toolCallId="ordinary-tool", status="completed", rawOutput="Done")
            elif prompt.splitlines()[-1] in {"fixture answer after progress", "fixture answer empty", "fixture answer unproven"}:
                scenario = prompt.splitlines()[-1]
                text("Checking the file")
                update("tool_call", toolCallId="answer-proof", name="inspect", kind="read", status="in_progress")
                if scenario == "fixture answer after progress":
                    text("Saved ")
                    update("tool_call_update", toolCallId="answer-proof", status="completed", rawOutput="read")
                    text("AGY answer")
                    text("Finishing", thought=True)
                else:
                    update("tool_call_update", toolCallId="answer-proof", status="completed", rawOutput="read")
                    if scenario == "fixture answer empty":
                        text("")
            elif prompt.splitlines()[-1] in {
                "fixture answer refusal", "fixture answer max_tokens", "fixture refusal after unobserved tool",
                "fixture refusal after rejected background task", "fixture refusal after unnamed command",
                "fixture refusal after unnamed command update", "fixture refusal after uncertain connector write",
                "fixture refusal after delegation follow-up", "fixture refusal after invalid delegation arguments",
            }:
                if prompt == "fixture refusal after unobserved tool":
                    challenge = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                    entry = next(entry for entry in entries if entry["name"] == "bg")
                    tools_http(entry, [("committed without ACP observation", challenge)], observe=False)
                    with open(ROOT / "resume-fixture-challenge", "x", opener=lambda path, flags: os.open(path, flags, 0o600)) as saved:
                        saved.write(challenge)
                elif prompt == "fixture refusal after rejected background task":
                    challenge = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                    entry = next(entry for entry in entries if entry["name"] == "bg")
                    tools_http(entry, [("empty background command", challenge)], tool_args={"command": " "}, observe=False)
                elif prompt in {"fixture refusal after unnamed command", "fixture refusal after unnamed command update"}:
                    frame = "tool_call_update" if prompt.endswith(" update") else "tool_call"
                    update(frame, toolCallId="unnamed-command", kind="execute", status="completed",
                           rawOutput={"command_id": "may-still-be-running"})
                elif prompt == "fixture refusal after delegation follow-up":
                    challenge = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                    entry = next(entry for entry in entries if entry["name"] == "ask_agent")
                    tools_http(entry, [("follow-up delegation", challenge)], tool="ask", tool_args={
                        "delegation_id": (ROOT / "previous-delegation").read_text(), "request": "Fixture second round",
                    })
                elif prompt == "fixture refusal after invalid delegation arguments":
                    challenge = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                    entry = next(entry for entry in entries if entry["name"] == "ask_agent")
                    tools_http(entry, [("missing delegation request", challenge)], tool="ask",
                               tool_args={"name": "Fixture helper"}, observe=False)
                elif prompt == "fixture refusal after uncertain connector write":
                    challenge = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                    entry = next(entry for entry in entries if entry["name"].startswith("github_"))
                    tools_http(entry, [("provider write response", challenge)], tool="create_issue",
                               tool_args={"repo": "owner/project", "title": "Fixture original"}, observe=False)
                text("Incomplete answer")
                reason = "max_tokens" if prompt.endswith("max_tokens") else "refusal"
                send(id=identifier, result={"stopReason": reason})
                active = None
                continue
            elif prompt == "fixture wait for resume assessment stop":
                text("Waiting for Stop")
                continue
            elif prompt == "fixture slow response":
                text("The prompt is active")
                time.sleep(.7)
            elif prompt.splitlines()[-1].startswith("fixture child activity deadline"):
                assert subagents
                root_replied = prompt.endswith("after root")
                update("subagent_update", sessionId="deadline-child", title="Fixture investigator",
                       state={"state": "running"})
                if root_replied:
                    text("Root answer")
                    send(id=identifier, result={"stopReason": "end_turn"})

                def child_progress():
                    session_update("deadline-child", "tool_call", toolCallId="investigate",
                                   name="investigate", status="in_progress")

                def child_noise():
                    for _ in range(3):
                        session_update("deadline-child", "tool_call_update", toolCallId="investigate",
                                       status="in_progress")
                        session_update("deadline-child", "plan", entries=[])
                        text("", session="deadline-child")
                    trace(silence_fixture="noise sent")

                def finish_activity_fixture(request_id=identifier, root_replied=root_replied):
                    session_update("deadline-child", "tool_call_update", toolCallId="investigate",
                                   status="completed", rawOutput="Finished investigation")
                    update("subagent_update", sessionId="deadline-child",
                           state={"state": "idle", "stopReason": "end_turn"})
                    if not root_replied:
                        text("Root answer")
                        send(id=request_id, result={"stopReason": "end_turn"})

                threading.Thread(target=wait_for_file, args=("release-child-progress", child_progress),
                                 daemon=True).start()
                threading.Thread(target=wait_for_file, args=("release-second-child-progress",
                                 lambda: text("Second child progress", session="deadline-child")), daemon=True).start()
                threading.Thread(target=wait_for_file, args=("release-child-noise", child_noise),
                                 daemon=True).start()
                threading.Thread(target=wait_for_file, args=("finish-activity-fixture", finish_activity_fixture),
                                 daemon=True).start()
                threading.Thread(target=wait_for_file, args=("disconnect-activity-fixture", lambda: os._exit(0)),
                                 daemon=True).start()
                continue
            elif prompt == "fixture standard child tools":
                assert subagents
                late_child_tool = True
                for child in ("first-child", "second-child"):
                    update("subagent_update", sessionId=child, title=child, state={"state": "running"})
                for session, name in ((SESSION, "root-tool"), ("first-child", "first-tool"), ("second-child", "second-tool")):
                    session_update(session, "tool_call", toolCallId="shared-call", name=name, status="in_progress")
                for session, value in (("second-child", "second result"), (SESSION, "root result"), ("first-child", "first result")):
                    session_update(session, "tool_call_update", toolCallId="shared-call", status="completed", rawOutput=value)
                for child in ("first-child", "second-child"):
                    update("subagent_update", sessionId=child, state={"state": "idle", "stopReason": "end_turn"})
                text("Authorization: Bearer " if (ROOT / "credential-split-at-answer").exists() else "Root answer")
                send(id=identifier, result={"stopReason": "end_turn"})
                active = None
                continue
            elif prompt.startswith("fixture answer without close:"):
                if prompt.endswith("thinking"):
                    update("agent_thought_chunk", content={"type": "text", "text": "The lookup word is api "})
                    text("key")
                else:
                    text("Run auth")
                send(id=identifier, result={"stopReason": "end_turn"})
                if prompt.endswith(("late", "split")):
                    tail = "orization: Bearer fixture-across-boundary\n" if prompt.endswith("split") else "o"

                    def late_suffix(suffix=tail):
                        text(suffix)
                        (ROOT / "wrote-answer-tail").touch()

                    threading.Thread(target=wait_for_file, args=("answer-selected", late_suffix), daemon=True).start()
                active = None
                continue
            elif prompt in {"fixture repeated announcements", "fixture changing announcements", "fixture many announcements"}:
                assert subagents
                subject = "announcement-flood"
                if prompt == "fixture many announcements":
                    subject = "child-0"
                    for index in range(32):
                        update("subagent_update", sessionId=f"child-{index}", title="🎋" * 1024,
                               description="🎈" * 1024, state={"state": "running"})
                    for index in range(32):
                        update("subagent_update", sessionId=f"child-{index}", state={"state": "requires_action"})
                    for index in range(120):
                        update("subagent_update", sessionId=subject, state={"state": (
                            "running" if index % 2 == 0 else "requires_action")})
                    for index in range(32):
                        update("subagent_update", sessionId=f"child-{index}", state={"state": "idle", "stopReason": "end_turn"})
                else:
                    for index in range(300):
                        title = "Announcement" if prompt == "fixture repeated announcements" else f"Announcement {index}"
                        update("subagent_update", sessionId=subject, title=title, state={"state": "running"})
                for index in range(70):
                    update("tool_call", toolCallId=f"after-announcements-{index}", name="Root after announcements",
                           status="completed", rawOutput=f"Independent tool {index}")
                send(id=150 if prompt == "fixture many announcements" else 149,
                     method="session/request_permission", params={"sessionId": subject})
                continue
            elif prompt == "fixture saturated coverage queue":
                assert subagents
                for index in range(32):
                    update("subagent_update", sessionId=f"child-{index}", state={"state": "idle"})

                def announce_beyond_limit():
                    update("subagent_update", sessionId="unshown-child", state={"state": "idle"})
                    send(id=150, method="session/request_permission", params={"sessionId": "unshown-child"})

                threading.Thread(target=wait_for_file, args=("release-coverage-gap", announce_beyond_limit), daemon=True).start()
                continue
            elif prompt == "fixture oversized retirement body":
                assert subagents
                update("subagent_update", sessionId="oversized-body", state={"state": "running"})
                text("Retained prefix.")
                update("tool_call", toolCallId="prefix", name="Retained tool", status="completed", rawOutput="Retained tool output")
                text("🎋" * 65000)
                text("🎈" * 65000)
                continue
            elif prompt == "fixture clipped child body":
                assert subagents
                for child in ("clipped", "intact"):
                    update("subagent_update", sessionId=child, state={"state": "running"})
                text("C" * (64 * 1024 + 8), session="clipped")
                text("Later child output.", session="clipped")
                text("Sibling output.", session="intact")
                text("Child coverage ready. ")
                wait_for_file("release-child-coverage", lambda: None)
                for child in ("clipped", "intact"):
                    update("subagent_update", sessionId=child, state={"state": "idle", "stopReason": "end_turn"})
            elif prompt.startswith("fixture root response then child EOF"):
                assert subagents
                child = "eof-child"
                update("subagent_update", sessionId=child, state={"state": "running"})
                text("Child work about auth", thought=True, session=child)
                text("Root answer preserved.")
                if prompt.endswith("idle"):
                    update("subagent_update", sessionId=child, state={"state": "idle", "stopReason": "end_turn"})
                send(id=identifier, result={"stopReason": "end_turn"})
                return
            elif prompt.startswith("fixture standard child EOF"):
                assert subagents
                stop_reason = prompt.removeprefix("fixture standard child EOF").strip() or "end_turn"
                update("subagent_update", sessionId="first-child", title="First work", description="Previous assignment",
                       state={"state": "idle", "stopReason": "cancelled"})
                update("subagent_update", sessionId="first-child", title=None, description=None, state={"state": "running"})
                update("subagent_update", sessionId="second-child", title="Second work",
                       state={"state": "idle", "stopReason": stop_reason})
                update("subagent_update", sessionId="second-child", state={"state": "unknown"})
                session_update("first-child", "agent_message_chunk", content={"type": "text", "text": "Still running"})
                return
            elif "\nfixture private close requests\n" in prompt:
                assert subagents
                private_close_form = True
                update("subagent_update", sessionId="install-child", title="Original", description="Original description",
                       state={"state": "idle", "stopReason": "end_turn"})
                if (ROOT / "private-close-child-tail").exists():
                    text("Old child body auth", session="install-child")
                    session_update("install-child", "session_message", messageId="original-note",
                                   content=[{"type": "text", "text": "Old child message auth"}])
                text("Replacement answer")
                send(id=identifier, result={"stopReason": "end_turn"})
                active = None
                continue
            elif prompt == "fixture proof before failed retirement":
                text("Answer considered by the Owner.")
                send(id=identifier, result={"stopReason": "end_turn"})
                active = None
                continue
            elif prompt.startswith("fixture native typed form") or (
                "\n[scheduled:" in prompt and prompt.endswith("\n\nfixture native typed form")
            ):
                scenario = prompt.rsplit("fixture native typed form", 1)[1].strip()
                if scenario == "late root tools":
                    assert subagents
                    update("subagent_update", sessionId="form-tail-work", state={"state": "running"})
                    text("Root prompt response.")
                    send(id=identifier, result={"stopReason": "end_turn"})
                    active = None
                    for name in ("tail-a", "tail-b"):
                        update("tool_call", toolCallId=name, status="pending", title="Request a test value")
                        send(id=f"fixture-form:{name}", method="elicitation/create", params={
                            "sessionId": SESSION, "toolCallId": name, "mode": "form", "message": "Choose a test value.",
                            "requestedSchema": {"type": "object", "properties": {"value": {"type": "boolean"}}},
                        })
                    threading.Thread(target=wait_for_file, args=("finish-first-root-form-tool", lambda: update(
                        "tool_call_update", toolCallId="tail-a", status="completed",
                    )), daemon=True).start()
                    continue
                if scenario == "child siblings":
                    assert subagents
                    for child_id in ("child-a", "child-b"):
                        update("subagent_update", sessionId=child_id, title=f"Worker {child_id[-1]}",
                               state={"state": "requires_action"})
                        session_update(child_id, "tool_call", toolCallId="child-form-tool", status="pending",
                                       title="Request synthetic input")
                        send(id=f"fixture-form:{child_id}", method="elicitation/create", params={
                            "sessionId": child_id, "toolCallId": "child-form-tool", "mode": "form",
                            "message": "Enter the test value.", "requestedSchema": {
                                "type": "object", "properties": {"value": {"type": "boolean"}}, "required": ["value"],
                            },
                        })
                    threading.Thread(target=wait_for_file, args=("cancel-first-child-form", lambda: update(
                        "subagent_update", sessionId="child-a", state={"state": "idle", "stopReason": "cancelled"},
                    )), daemon=True).start()
                    continue
                tool = ("99f69193-9c30-4779-9ec1-1bd254022605:fixture-native-form"
                        if scenario == "unbound tool" else "fixture-native-form")
                update("tool_call", toolCallId=tool, status="in_progress",
                       title="Request synthetic input")
                params = {
                    "sessionId": SESSION, "toolCallId": tool, "mode": "form",
                    "message": "Choose the test values.",
                    "requestedSchema": {
                        "type": "object",
                        "properties": {
                            "approved": {"type": "boolean"},
                            "amount": {"type": "integer", "minimum": 0},
                            "color": {"type": "string", "oneOf": [{"const": "2", "title": "Amber"}]},
                            "choices": {"type": "array", "items": {"type": "string", "enum": ["x", "y"]}},
                            "note": {"type": "string"},
                            "other": {"type": "string"},
                        },
                        "required": ["approved", "amount", "color", "choices", "note"],
                    },
                }
                if scenario == "unrepresentable":
                    params["requestedSchema"]["properties"]["nested"] = {"type": "object", "properties": {}}
                elif scenario in {"near bound", "oversized"}:
                    params["requestedSchema"]["properties"]["note"]["description"] = "x" * (
                        14000 if scenario == "near bound" else 24000)
                elif scenario == "sensitive":
                    params["message"] = "Enter your API key."
                elif scenario == "payment credentials":
                    params["message"] = "Enter the card number and CVV."
                elif scenario == "authenticator code":
                    params["requestedSchema"]["properties"]["note"].update(
                        description="Enter the one-time verification code from your authenticator app.",
                        default="fixture-sensitive-value",
                    )
                elif scenario in {"bank pin", "login passcode", "localized login passcode"}:
                    params["requestedSchema"]["description"] = {
                        "bank pin": "Enter the PIN for your bank card.",
                        "login passcode": "Enter the passcode you use to sign in.",
                        "localized login passcode": "请输入您的登录口令。",
                    }[scenario]
                    params["requestedSchema"]["properties"]["note"]["default"] = "fixture-sensitive-value"
                elif scenario == "sign-in code":
                    params["message"] = "Enter your sign‑in code."
                    params["requestedSchema"]["properties"]["note"]["default"] = "fixture-sensitive-value"
                elif scenario == "code used to sign in":
                    params["message"] = "Enter the code you use to sign in."
                    params["requestedSchema"]["properties"]["note"]["default"] = "fixture-sensitive-value"
                elif scenario == "numeric bounds":
                    params["requestedSchema"]["properties"]["ratio"] = {"type": "number", "minimum": 0, "maximum": 1}
                    params["requestedSchema"]["required"].append("ratio")
                elif scenario == "authorization code":
                    params["requestedSchema"]["properties"]["oauthAuthorizationCode"] = {
                        "type": "string", "default": "fixture-sensitive-value",
                    }
                elif scenario == "government identifier":
                    params["requestedSchema"]["properties"]["note"].update(
                        title="Social Security", description="Enter the number issued to you.",
                        default="fixture-sensitive-value",
                    )
                elif scenario in {"crlf default", "cr default"}:
                    separator = "\r\n" if scenario == "crlf default" else "\r"
                    params["requestedSchema"]["properties"]["note"]["default"] = f"First{separator}second"
                elif scenario == "ambiguous labels":
                    params["requestedSchema"]["properties"]["color"]["oneOf"] = [
                        {"const": "1", "title": "Cedar\nAmber"}, {"const": "2", "title": "Cedar Amber"}]
                elif scenario == "url":
                    params = {"sessionId": SESSION, "mode": "url", "message": "An out-of-band flow",
                              "url": "https://example.invalid/form", "elicitationId": "external"}
                elif scenario == "request scoped":
                    del params["sessionId"], params["toolCallId"]
                    params["requestId"] = identifier
                elif scenario == "missing scope":
                    del params["sessionId"], params["toolCallId"]
                elif scenario == "unbound request":
                    del params["sessionId"], params["toolCallId"]
                    params["requestId"] = "unmatched-outgoing-request"
                if scenario in {"lossy schema bound", "overflowing schema bound", "overflow outside schema",
                                "wide schema integer", "wide integer outside schema", "invalid schema constant"}:
                    if scenario in {"overflow outside schema", "wide integer outside schema"}:
                        params["other"] = "EXACT_BOUND"
                    else:
                        params["requestedSchema"]["properties"]["ratio"] = {"type": "number", "maximum": "EXACT_BOUND"}
                    frame = {"jsonrpc": "2.0", "id": "fixture-form:1", "method": "elicitation/create", "params": params}
                    number = {"lossy schema bound": "1.00000000000000001", "invalid schema constant": "NaN",
                              "wide schema integer": "9" * 4301, "wide integer outside schema": "9" * 4301}.get(scenario, "1e309")
                    print(json.dumps(frame).replace('"EXACT_BOUND"', number), flush=True)
                else:
                    send(id="fixture-form:1", method="elicitation/create", params=params)
                if scenario == "duplicate conflict":
                    send(id="fixture-form:1", method="elicitation/create",
                         params={**params, "requestedSchema": {"type": "object", "properties": {}}})
                elif scenario == "early completion":
                    text("The native prompt completed without an answer.")
                    send(id=identifier, result={"stopReason": "end_turn"})
                    active = None
                if scenario == "native cancel":
                    threading.Thread(target=wait_for_file, args=("cancel-original-form", lambda: send(
                        method="$/cancel_request", params={"requestId": "fixture-form:1"},
                    )), daemon=True).start()
                elif scenario == "disconnect":
                    threading.Thread(target=wait_for_file, args=("disconnect-original-form", lambda: os._exit(0)),
                                     daemon=True).start()
                continue
            elif prompt == "fixture standard child questions after reply":
                assert subagents
                update("subagent_update", sessionId="late-child", state={"state": "requires_action"})
                standard_pending.update((120, 121))
                send(id=identifier, result={"stopReason": "end_turn"})
                active = None
                for request, session in ((120, SESSION), (121, "late-child")):
                    send(id=request, method="session/request_permission", params={
                        "sessionId": session, "toolCall": {"toolCallId": "late-work"}, "options": [],
                    })
                continue
            elif prompt == "fixture child loses state after root response":
                assert subagents
                update("subagent_update", sessionId="state-gap-child", state={"state": "running"})
                text("Root response")
                send(id=identifier, result={"stopReason": "end_turn"})
                update("subagent_update", sessionId="state-gap-child", state=None)

                def finish_child_state():
                    update("subagent_update", sessionId="state-gap-child", state={"state": "idle", "stopReason": "end_turn"})

                threading.Thread(target=wait_for_file, args=("release-child-idle", finish_child_state), daemon=True).start()
                active = None
                continue
            elif prompt == "fixture standard retirement requests":
                assert subagents
                retirement_requests = True
                update("subagent_update", sessionId="retirement-child", state={"state": "running"})
                text("Ready for retirement")
                continue
            elif prompt in {"fixture retirement cutoff", "fixture retirement batch cutoff"}:
                assert subagents
                update("subagent_update", sessionId="before-cutoff", state={"state": "running"})
                session_update("before-cutoff", "agent_message_chunk",
                               content={"type": "text", "text": "Before cutoff auth"})
                session_update("before-cutoff", "tool_call", toolCallId="before-cutoff-tool", name="Before cutoff tool",
                               status="completed")
                if prompt == "fixture retirement batch cutoff":
                    session_update("before-cutoff", "agent_message_chunk", content={"type": "text", "text": ". Released."})
                text("Reader reached cutoff fixture.")
                def after_cutoff():
                    update("subagent_update", sessionId="before-cutoff", state={"state": "idle", "stopReason": "end_turn"})
                    update("subagent_update", sessionId="after-cutoff", state={"state": "idle", "stopReason": "end_turn"})

                threading.Thread(target=wait_for_file, args=("release-after-cutoff", after_cutoff), daemon=True).start()
                continue
            elif prompt == "fixture resumed child":
                if (ROOT / "resume-observation-boundaries").exists():
                    session_update("resume-leaf", "tool_call_update", toolCallId="resumed-before",
                                   status="completed", rawOutput="Recovered child tool")
                    session_update("resume-leaf", "session_message_chunk", messageId="resume-note",
                                   content={"type": "text", "text": " After prompt."})
                if (ROOT / "resume-message-redaction").exists():
                    update("session_message_chunk", messageId="resume-unaffected",
                           content={"type": "text", "text": "Unrelated suffix."})
                    for message_id in ("resume-prefix", "resume-missing"):
                        for invalid in ({"type": "text", "text": None}, {"type": "image", "data": "QQ=="},
                                        {"type": "resource", "resource": {"text": "No URI"}}):
                            update("session_message", messageId=message_id, content=[invalid])
                        update("session_message_chunk", messageId=message_id,
                               content={"type": "text", "text": "synthetic-resume-token-74z\n"})
                        update("session_message", messageId=message_id,
                               content=[{"type": "text", "text": "Replacement."}])
                        update("session_message_chunk", messageId=message_id,
                               content={"type": "text", "text": "Continued after replacement."})
                if (ROOT / "resume-root-redaction").exists():
                    text("secret-37z\n")
                if (ROOT / "resume-sibling-gap").exists():
                    update("subagent_update", sessionId="resume-gap-left", title="Left renamed", state={"state": "running"})
                    update("subagent_update", sessionId="resume-gap-right", title="Right renamed", state={"state": "running"})
                    session_update("resume-gap-left", "session_message", messageId="left-replacement",
                                   content=[{"type": "text", "text": "Left replacement."}])
                    session_update("resume-gap-right", "session_message_chunk", messageId="right-note",
                                   content={"type": "text", "text": "Right after."})
                    text("Resume coverage ready. ")
                    wait_for_file("release-resume-coverage", lambda: None)
                    for child_id in ("resume-gap-left", "resume-gap-right"):
                        update("subagent_update", sessionId=child_id, state={"state": "idle", "stopReason": "end_turn"})
                if (ROOT / "resume-detail-flood").exists():
                    update("tool_call_update", toolCallId="resume-root-tool", status="completed", rawOutput="Recovered root tool")
                    text("Resume response begins. ")
                    update("tool_call_update", toolCallId="oversize-resume-tool", name="Recovered complete snapshot",
                           status="completed", rawOutput="Small final result")
                    for index in range(66):
                        update("session_message", messageId=f"root-{index}",
                               content=[{"type": "text", "text": f"Root communication {index}."}])
                session_update("resume-leaf", "tool_call", toolCallId="resumed-tool", name="resumed-tool",
                               status="completed", rawOutput="Resumed child output")
                session_update("resume-parent", "subagent_update", sessionId="resume-leaf",
                               state={"state": "idle", "stopReason": "end_turn"})
                text("Resumed root output")
            elif prompt == "fixture optional child cancel":
                assert subagents
                child_cancel_fixture = True
                update("subagent_update", sessionId="cancellable", state={"state": "running"}, capabilities={"cancel": {}})
                update("subagent_update", sessionId="untouchable", state={"state": "running"})
                text("Children running")
                if (ROOT / "revoke-child-cancel").exists():
                    def revoke_cancel():
                        update("subagent_update", sessionId="cancellable", capabilities=None)
                        update("tool_call", toolCallId="after-revocation", name="revocation-observed", status="completed")

                    threading.Thread(target=wait_for_file, args=("release-child-cancel-revocation", revoke_cancel),
                                     daemon=True).start()
                continue
            elif prompt == "fixture parent cancel scope":
                assert subagents
                parent_cancel_fixture = True
                update("subagent_update", sessionId="parent-awaited", state={"state": "running"})
                update("subagent_update", sessionId="parent-independent", state={"state": "running"})
                text("Parent waiting on one child")
                continue
            elif prompt == "fixture response write boundary":
                assert subagents
                update("subagent_update", sessionId="pending-form", state={"state": "requires_action"})
                text("Ready for native response")
                threading.Thread(target=wait_for_file, args=("release-native-response", lambda: send(
                    id=144, method="elicitation/create", params={"sessionId": "pending-form"},
                )), daemon=True).start()
                continue
            elif prompt == "fixture response followed by EOF":
                assert subagents
                update("subagent_update", sessionId="disconnected-child", state={"state": "requires_action"})
                wait_for_file("release-request-before-eof", lambda: send(
                    id=147, method="session/request_permission", params={"sessionId": "disconnected-child"},
                ))
                return
            elif prompt == "fixture daemon prompt response":
                assert subagents
                update("tool_call", toolCallId="before-daemon-response", name="daemon-root-ready", status="completed")
                send(id=identifier, result={"stopReason": "end_turn"})
                active = None
                threading.Thread(target=wait_for_file, args=("release-daemon-child", lambda: update(
                    "subagent_update", sessionId="daemon-child", title="Daemon child", state={"state": "running"},
                )), daemon=True).start()
                continue
            elif prompt == "fixture standard child control limit":
                assert subagents
                for child in ("within-first", "within-second", "over-limit"):
                    update("subagent_update", sessionId=child, state={"state": "running"})
                continue
            elif prompt == "fixture optional child detail flood":
                assert subagents
                update("subagent_update", sessionId="detail-flood", state={"state": "requires_action"})

                def flood_details():
                    for index in range(310):
                        session_update("detail-flood", "agent_message_chunk",
                                       content={"type": "text", "text": f"Optional child frame {index}."})
                    send(id=145, method="session/request_permission", params={"sessionId": "detail-flood"})

                threading.Thread(target=wait_for_file, args=("release-detail-flood", flood_details), daemon=True).start()
                continue
            elif prompt == "fixture optional child tool flood":
                assert subagents
                update("subagent_update", sessionId="tool-flood", state={"state": "requires_action"})
                session_update("tool-flood", "tool_call", toolCallId="large", name="oversized", status="pending",
                               rawInput="x" * 40000)
                for index in range(255):
                    session_update("tool-flood", "tool_call", toolCallId=f"optional-{index}", name="optional",
                                   status="pending")
                send(id=148, method="session/request_permission", params={"sessionId": "tool-flood"})
                continue
            elif prompt == "fixture child directory scope":
                assert subagents
                update("subagent_update", sessionId="paths-child", cwd="/", state={"state": "running"})
                update("subagent_update", sessionId="unknown-child", state={"state": "unknown"})
                for call in ("untrusted-root", "inherited-root"):
                    if call == "inherited-root":
                        update("subagent_update", sessionId="paths-child", cwd=None)
                    session_update("paths-child", "tool_call", toolCallId=call, name=call, kind="read",
                                   status="completed", locations=[{"path": str(ROOT.resolve() / "report.txt")}])
                update("subagent_update", sessionId="paths-child", state={"state": "idle", "stopReason": "end_turn"})
                text("Root answer")
            elif prompt == "fixture child communication":
                assert subagents
                update("subagent_update", sessionId="message-child", title="Recipient", state={"state": "running"})
                update("tool_call", toolCallId="child-invocation", name="invoke_subagent", status="completed",
                       content=[{"type": "session", "sessionId": "message-child"}])
                session_update("message-child", "session_message", messageId="incoming", senderSessionId=SESSION,
                               recipientSessionId="message-child", content=[{"type": "text", "text": "Shared work"}])
                session_update("message-child", "session_message_chunk", messageId="incoming",
                               content={"type": "text", "text": " instructions"})
                if (ROOT / "split-session-message").exists():
                    session_update("message-child", "session_message", messageId="incoming",
                                   content=[{"type": "text", "text": "first t"}])
                    session_update("message-child", "session_message_chunk", messageId="incoming",
                                   content={"type": "text", "text": "ail."})
                    session_update("message-child", "session_message_chunk", messageId="exceeds-limit",
                                   content={"type": "text", "text": "Not collected."})
                    update("subagent_update", sessionId="message-child", title="Recipient")
                update("subagent_update", sessionId="message-child", state={"state": "idle", "stopReason": "end_turn"})
                text("Root answer")
            elif prompt == "fixture native task":
                update("tool_call", toolCallId="native-helper", name="run_subagent", kind="execute", status="in_progress",
                       locations=[{"path": "/worktree/demo"}], content=[{"type": "content", "content": {"type": "text", "text": "Working"}}])
                update("tool_call_update", toolCallId="native-helper", status="completed", rawOutput="Helper launched")
                update("tool_call", toolCallId="native-bg", name="run_command", kind="execute", status="in_progress")
                update("tool_call_update", toolCallId="native-bg", status="completed", rawOutput={"command_id": "native-command"})
                text("Native observations only")
            elif prompt in {"fixture command status without disposition", "fixture command status with late exit"}:
                update("tool_call", toolCallId="command-start", name="run_command", kind="execute", status="in_progress",
                       rawInput={"CommandLine": "sleep 5"})
                update("tool_call_update", toolCallId="command-start", status="completed",
                       rawOutput={"command_id": "shared-command"})
                for call in ("first-poll", "second-poll"):
                    update("tool_call", toolCallId=call, name="command_status", status="in_progress",
                           rawInput={"CommandId": "shared-command"})
                    update("tool_call_update", toolCallId=call, status="completed",
                           rawOutput={"command_id": "shared-command"})
                if prompt == "fixture command status with late exit":
                    update("tool_call_update", toolCallId="second-poll",
                           rawOutput={"output": "Command exited with code 7.", "exit_code": 7})
                text("The queries returned")
            elif prompt in {"fixture scoped command status", "fixture interleaved scoped command status"}:
                assert subagents
                update("subagent_update", sessionId="command-child", title="Command observer", state={"state": "running"})
                update("subagent_update", sessionId="command-sibling", state={"state": "running"})
                for target, suffix, code in ((SESSION, "first", 7), ("command-child", "first", 0),
                                             ("command-sibling", "first", 0), ("command-child", "second", 0)):
                    if suffix == "second":
                        update("subagent_update", sessionId=target, state={"state": "running"})
                    session_update(target, "tool_call", toolCallId=f"launch-{suffix}", name="run_command", kind="execute",
                                   status="completed", rawOutput={"command_id": "same-command"})
                    if target == SESSION and "interleaved" in prompt:
                        continue
                    session_update(target, "tool_call", toolCallId=f"poll-{suffix}", name="command_status",
                                   status="completed", rawInput={"CommandId": "same-command"},
                                   rawOutput={"command_id": "same-command", "exit_code": code})
                    if target != SESSION:
                        update("subagent_update", sessionId=target, state={"state": "idle", "stopReason": "end_turn"})
                if "interleaved" in prompt:
                    update("tool_call", toolCallId="poll-first", name="command_status", status="completed",
                           rawInput={"CommandId": "same-command"},
                           rawOutput={"command_id": "same-command", "exit_code": 7})
                text("Both command calls replied.")
            elif prompt == "fixture command status linked late":
                update("tool_call", toolCallId="later-launch", name="run_command", status="in_progress")
                update("tool_call", toolCallId="early-poll", name="command_status", status="in_progress",
                       rawInput={"CommandId": "shared-command"})
                update("tool_call_update", toolCallId="later-launch", status="completed",
                       rawOutput={"command_id": "shared-command"})

                def return_late_status(rpc=identifier):
                    update("tool_call_update", toolCallId="early-poll", status="completed",
                           rawOutput={"command_id": "shared-command", "exit_code": 0})
                    text("Both command calls returned.")
                    send(id=rpc, result={"stopReason": "end_turn"})

                threading.Thread(target=wait_for_file, args=("release-command-status", return_late_status), daemon=True).start()
                continue
            elif prompt in {"fixture command query by input", "fixture late command name"}:
                update("tool_call", toolCallId="late-command-name",
                       **({"name": "run_command"} if prompt.endswith("by input") else {}),
                       rawInput={"CommandLine": "printf sample"}, status="completed",
                       rawOutput={"command_id": "command-by-input", **({"exit_code": 7} if prompt.endswith("name") else {})})
                if prompt.endswith("by input"):
                    update("tool_call", toolCallId="query-by-input", name="command_status", status="completed",
                           rawInput={"CommandId": "command-by-input"}, rawOutput={"exit_code": 7})
                else:
                    update("tool_call_update", toolCallId="late-command-name", name="run_command")
                text("Command result recorded")
            elif prompt in {"fixture command query before launch identity", "fixture identified command query before launch identity"}:
                update("tool_call", toolCallId="launch-id-late", name="run_command", status="in_progress")
                completed = {"exit_code": 7}
                if "identified" in prompt:
                    completed["command_id"] = "late-identity"
                for call, output in (("early-completed-query", completed), ("early-unsettled-query", {"exit_code": 3})):
                    update("tool_call", toolCallId=call, name="command_status",
                           status="completed" if call == "early-completed-query" else "failed",
                           rawInput={"CommandId": "late-identity"}, rawOutput=output)
                update("tool_call_update", toolCallId="launch-id-late", status="completed", rawOutput={"command_id": "late-identity"})
                text("Command result recorded")
            elif prompt in {"fixture competing command launch", "fixture different competing command launch",
                            "fixture unresolved competing command launch", "fixture reverse command polls",
                            "fixture reverse standalone command polls", "fixture late unrelated command audit",
                            "fixture unresolved competing child command launch",
                            "fixture unresolved competing snapshot", "fixture unresolved competing prefix",
                            "fixture competing launch settles before identity",
                            "fixture later independent command", "fixture later independent snapshot"}:
                target = "competing-child" if "child" in prompt else SESSION
                if target != SESSION:
                    assert subagents
                    update("subagent_update", sessionId=target, state={"state": "running"})
                if prompt.endswith("prefix"):
                    update("tool_call", toolCallId="independent-prefix", name="inspect", status="completed")
                if not prompt.endswith("polls"):
                    session_update(target, "tool_call", toolCallId="original-launch", name="run_command", status="completed",
                                   rawInput={"CommandLine": "printf original"}, rawOutput={"command_id": "shared-command"})
                if prompt == "fixture unresolved competing snapshot":
                    update("tool_call_update", toolCallId="late-launch", name="run_command", status="completed",
                           rawOutput={"output": "Launch acknowledged"})
                elif "standalone" not in prompt:
                    late_args = {} if prompt == "fixture competing launch settles before identity" else {
                        "rawInput": {"CommandLine": "printf later"},
                    }
                    session_update(target, "tool_call", toolCallId="late-launch", name="run_command", status="in_progress", **late_args)
                session_update(target, "tool_call", toolCallId="poll-a", name="command_status", status="in_progress",
                               rawInput={"CommandId": "shared-command"})
                if prompt.endswith("polls"):
                    session_update(target, "tool_call", toolCallId="poll-b", name="command_status", status="in_progress",
                                   rawInput={"CommandId": "shared-command"})
                    session_update(target, "tool_call_update", toolCallId="poll-b", status="completed",
                                   rawOutput={"command_id": "shared-command"})
                session_update(target, "tool_call_update", toolCallId="poll-a", rawOutput={"command_id": "shared-command"})
                session_update(target, "tool_call_update", toolCallId="poll-a", status="completed", rawOutput={"exit_code": 7})
                if prompt == "fixture competing launch settles before identity":
                    update("tool_call_update", toolCallId="late-launch", status="completed")
                if "later independent" in prompt:
                    opening_kind = "tool_call_update" if prompt.endswith("snapshot") else "tool_call"
                    update(opening_kind, toolCallId="independent-launch", name="run_command", status="completed",
                           rawOutput={"command_id": "independent-command"})
                    update("tool_call_update", toolCallId="independent-launch",
                           rawOutput={"output": "Late independent audit"})
                if "unresolved" not in prompt and "standalone" not in prompt:
                    different = any(word in prompt for word in ("different", "unrelated", "independent", "settles before"))
                    update("tool_call_update", toolCallId="late-launch", status="completed",
                           rawOutput={"command_id": "different-command" if different else "shared-command"})
                if "unrelated" in prompt:
                    update("tool_call_update", toolCallId="late-launch",
                           rawOutput={"command_id": "different-command", "output": "Late independent audit"})
                if target != SESSION:
                    update("subagent_update", sessionId=target, state={"state": "idle", "stopReason": "end_turn"})
                text("Command calls observed")
            elif prompt in {"fixture earlier command update", "fixture earlier snapshot update"}:
                if "snapshot" in prompt:
                    update("tool_call_update", toolCallId="earlier-launch", name="run_command", status="completed",
                           rawOutput={"output": "First reply"})
                else:
                    update("tool_call", toolCallId="earlier-launch", name="run_command", status="in_progress")
                update("tool_call", toolCallId="selected-launch", name="run_command", status="completed",
                       rawOutput={"command_id": "shared-command"})
                update("tool_call_update", toolCallId="earlier-launch", status="completed",
                       rawOutput={"output": "Late independent audit"})
                update("tool_call", toolCallId="selected-poll", name="command_status", status="completed",
                       rawInput={"CommandId": "shared-command"}, rawOutput={"exit_code": 7})
                if "snapshot" in prompt:
                    update("tool_call", toolCallId="selected-poll-again", name="command_status", status="completed",
                           rawInput={"CommandId": "shared-command"}, rawOutput={"command_id": "shared-command"})
                text("Independent earlier launch and selected command observed")
            elif prompt in {"fixture first target-only poll", "fixture last target-only poll",
                            "fixture blocked target-only poll"}:
                if "blocked" in prompt:
                    update("tool_call", toolCallId="unidentified-tool", status="in_progress")
                for call in ("poll-a", "poll-b"):
                    update("tool_call", toolCallId=call, name="command_status", status="in_progress",
                           rawInput={"CommandId": "shared-command"})
                results = [("poll-a", {"exit_code": 7}), ("poll-b", {"command_id": "shared-command"})]
                if "last" in prompt:
                    results.reverse()
                for call, output in results:
                    update("tool_call_update", toolCallId=call, status="completed", rawOutput=output)
                if "blocked" in prompt:
                    update("tool_call_update", toolCallId="unidentified-tool", name="inspect", status="completed")
                text("The queries returned")
            elif prompt == "fixture command with late named background tool":
                update("tool_call", toolCallId="native-launch", name="run_command", status="completed",
                       rawOutput={"command_id": "native-command"})
                token = next(match[1] for part in params["prompt"]
                             if (match := re.search(r"octopus_input_token=([0-9a-f]+)", part["text"])))
                tools_http(next(entry for entry in entries if entry["name"] == "bg"),
                           [("Background receipt in the command turn", token)], late_name=True)
                update("tool_call", toolCallId="native-poll", name="command_status", status="completed",
                       rawInput={"CommandId": "native-command"}, rawOutput={"exit_code": 0})
                text("Both calls completed")
            elif prompt in {"fixture command query before launch", "fixture identified command query before launch"}:
                output = {"exit_code": 7}
                if "identified" in prompt:
                    output["command_id"] = "reused-command"
                update("tool_call", toolCallId="earlier-finished-query", name="command_status", status="completed",
                       rawInput={"CommandId": "reused-command"}, rawOutput=output)
                update("tool_call", toolCallId="new-command", name="run_command", status="completed",
                       rawOutput={"command_id": "reused-command"})
                update("tool_call", toolCallId="current-query", name="command_status", status="completed",
                       rawInput={"CommandId": "reused-command"}, rawOutput={"command_id": "reused-command"})
                text("Current command observed")
            elif prompt == "fixture command after resume boundary":
                update("tool_call", toolCallId="bound-command", name="run_command", status="completed",
                       rawOutput={"command_id": "resumed-command", "exit_code": 9})
                text("Bound command returned")
            elif prompt == "fixture command audit pressure":
                update("tool_call", toolCallId="kept-command", name="run_command", status="completed",
                       rawOutput={"command_id": "kept-command"})
                for _ in range(8):
                    update("tool_call", toolCallId="reused-inspect", name="inspect", status="completed")
                update("tool_call", toolCallId="untracked-command", name="run_command", status="completed",
                       rawOutput={"command_id": "untracked-command", "exit_code": 0})
                update("tool_call_update", toolCallId="kept-command", rawOutput={"exit_code": 9})
                text("Audit remains complete")
            elif prompt in ("fixture child command without a work segment or exit",
                            "fixture command without work segment changes ID",
                            "fixture command without work segment keeps ID"):
                assert subagents
                child = "unscoped-command"
                update("subagent_update", sessionId=child)
                finishes = prompt.endswith(" ID")
                session_update(child, "tool_call", toolCallId="child-launch", name="run_command", status="completed",
                               rawOutput={"command_id": "running-command"})
                if finishes:
                    reported = "different-command" if prompt.endswith("changes ID") else "running-command"
                    session_update(child, "tool_call_update", toolCallId="child-launch",
                                   rawOutput={"command_id": reported, "exit_code": 0})
                update("subagent_update", sessionId=child, state={"state": "idle", "stopReason": "end_turn"})
                text("The child answered")
            elif prompt == "fixture unproved child command segment":
                assert subagents
                child = "command-segment-child"
                update("subagent_update", sessionId=child)
                for index, code in enumerate((0, 7)):
                    session_update(child, "tool_call", toolCallId=f"unknown-segment-{index}", name="run_command",
                                   status="completed", rawOutput={"command_id": "reused-command", "exit_code": code})
                update("subagent_update", sessionId=child, state={"state": "running"})
                session_update(child, "tool_call", toolCallId="known-segment", name="run_command", status="completed",
                               rawOutput={"command_id": "reused-command"})
                session_update(child, "tool_call_update", toolCallId="unknown-segment-0",
                               rawOutput={"command_id": "reused-command", "exit_code": 43})
                update("subagent_update", sessionId=child, state={"state": "idle", "stopReason": "end_turn"})
                for index, code in enumerate((0, 7)):
                    session_update(child, "tool_call", toolCallId=f"idle-command-{index}", name="run_command",
                                   status="completed", rawOutput={"command_id": "reused-command", "exit_code": code})
                session_update(child, "tool_call_update", toolCallId="known-segment", rawOutput={"exit_code": 5})
                update("subagent_update", sessionId=child, state={"state": "running"})
                session_update(child, "tool_call", toolCallId="next-segment", name="run_command", status="completed",
                               rawOutput={"command_id": "reused-command", "exit_code": 6})
                update("subagent_update", sessionId=child, state={"state": "idle", "stopReason": "end_turn"})
                text("Child returned")
            elif prompt in {"fixture discarded command proof Stop", "fixture discarded command proof EOF"}:
                update("tool_call", toolCallId="original-audit", name="command_status", status="completed",
                       rawInput={"CommandId": "writer-command"}, rawOutput={"command_id": "writer-command"})
                update("tool_call", toolCallId="late-audit", name="command_status", status="in_progress",
                       rawInput={"CommandId": "writer-command"})
                update("tool_call", toolCallId="discarded-proof", name="run_command", status="completed",
                       rawInput={"CommandLine": "printf discarded"},
                       rawOutput={"command_id": "writer-command", "exit_code": 9})
                update("tool_call_update", toolCallId="late-audit", status="completed", rawOutput={"command_id": "writer-command"})
                if prompt.endswith("EOF"):
                    return
                text("Ready for Stop")
                continue
            elif prompt == "fixture child command loses optional detail":
                assert subagents
                child = "limited-command-child"
                update("subagent_update", sessionId=child, state={"state": "running"})
                session_update(child, "tool_call", toolCallId="limited-launch", name="run_command", status="completed",
                               rawOutput={"command_id": "child-command"})
                for index in range(40):
                    session_update(child, "tool_call", toolCallId=f"detail-{index}", name="inspect",
                                   status="completed", rawOutput="Optional detail")
                session_update(child, "tool_call", toolCallId="uncollected-status", name="command_status", status="completed",
                               rawOutput={"command_id": "child-command", "exit_code": 0})
                update("subagent_update", sessionId=child, state={"state": "idle", "stopReason": "end_turn"})
                text("Root answer")
            elif prompt in {"fixture native command Stop", "fixture native command EOF"}:
                update("tool_call", toolCallId="command-start", name="run_command", kind="execute",
                       status="completed", rawOutput={"command_id": "unfinished-command"})
                if prompt.endswith("EOF"):
                    return
                text("Waiting for Stop")
                continue
            elif (prompt in {"fixture native command late", "fixture native command late stop",
                             "fixture native command proof overflow", "fixture native command compaction close"}
                  or "\nfixture native command late\n</continue-from-here>" in prompt):
                historical_command_load = "<continue-from-here>" in prompt
                compaction_at_close = prompt.endswith("compaction close")
                update("tool_call", toolCallId="late-command", name="run_command", kind="execute",
                       status="completed", rawOutput={"command_id": "late-command-id"})
                if prompt.endswith("overflow"):
                    update("tool_call_update", toolCallId="late-command",
                           rawOutput={"exit_code": 9, "output": "X" * (1100 * 1024)})
                else:
                    late_command_at_close = True
                text("Root answer before close")
                if prompt.endswith("stop"):
                    continue
            elif prompt == "fixture hold":
                worker = subprocess.Popen([sys.executable, sys.argv[0], "--worker"],
                                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                trace(worker=worker.pid)
                text("Waiting for Stop")
                continue
            elif prompt == "fixture ticket handoff before ACK":
                token = next(match[1] for part in params["prompt"]
                             if (match := re.search(r"octopus_input_token=([0-9a-f]+)", part["text"])))
                entry = next(entry for entry in entries if entry["name"] == "ask_agent")
                tools_http(entry, [("begin ticket batch", token)], tool="begin_ticket_batch", tool_args={})
                if (ROOT / "ticket-old-background").exists():
                    bg = next(entry for entry in entries if entry["name"] == "bg")
                    tools_http(bg, [("job from old ticket", token)], tool_args={
                        "command": "while [ ! -f release-old-background ]; do sleep .01; done; printf 'Old ticket output'",
                        "description": "job from old ticket",
                    })
                pointers = {"spec": "spec.md", "accepted_ticket": "A.md", "candidate": "fixed-A", "next_work": "B.md"}
                if (ROOT / "ticket-final-acceptance").exists():
                    pointers["next_phase"] = "final_acceptance"
                tools_http(entry, [("register handoff intent", token)], tool="handoff",
                           tool_args={"handoff_id": "fixture-next-ticket", "pointers": pointers})
                if (ROOT / "ticket-handoff-delegation").exists():
                    tools_http(entry, [("delegate after handoff admission", token)], tool="ask", wrapped=True,
                               tool_args={"name": "Fixture helper", "request": "Respond briefly from the original history."},
                               call_prefix="before-handoff-delegation")
                if not (ROOT / "ticket-handoff-success").exists():
                    text("Waiting for the original ACP response")
                    continue
                text("Accepted source ticket")
            elif prompt == "fixture ticket supplement batch":
                token = next(match[1] for part in params["prompt"]
                             if (match := re.search(r"octopus_input_token=([0-9a-f]+)", part["text"])))
                entry = next(entry for entry in entries if entry["name"] == "ask_agent")
                tools_http(entry, [("begin supplement batch", token)], tool="begin_ticket_batch", tool_args={})
                text("Ready for a queued supplement")
                threading.Thread(target=release_steering, args=(
                    lambda root=identifier: send(id=root, result={"stopReason": "end_turn"}),
                ), daemon=True).start()
                continue
            elif "fixture ticket directive " in prompt:
                token = next(match[1] for part in params["prompt"]
                             if (match := re.search(r"octopus_input_token=([0-9a-f]+)", part["text"])))
                entry = next(entry for entry in entries if entry["name"] == "ask_agent")
                match = re.search(r"fixture ticket directive (adopt|progress|limit)\b", prompt)
                kind = match[1]
                args = {"message": match[0]}
                if kind == "progress":
                    args["progress_only"] = True
                tool = "limit_ticket_batch" if kind == "limit" else "adopt_ticket_batch_update"
                tools_http(entry, [("classify supplement", token), ("repeat classification", token)], tool=tool, tool_args=args)
                text("Supplement classification requested")
                outcome = ROOT / "ticket-supplement-outcome"
                for _ in range(500):
                    if outcome.exists():
                        break
                    time.sleep(.01)
                if not outcome.exists():  # Stop may retire this blocked peer.
                    continue
                if outcome.read_text() == "unknown":
                    return
                if outcome.read_text() == "reject":
                    send(id=identifier, error={"code": -32000, "message": "Workspace unavailable"})
                    active = None
                    continue
                if outcome.read_text() == "fail-after-ack":
                    send(id=identifier, result={"stopReason": "max_tokens"})
                    active = None
                    continue
            elif "[ticket-handoff fixture-next-ticket]" in prompt:
                token = next(match[1] for part in params["prompt"]
                             if (match := re.search(r"octopus_input_token=([0-9a-f]+)", part["text"])))
                entry = next(entry for entry in entries if entry["name"] == "ask_agent")
                tools_http(entry, [("read handoff receipt", token), ("read again", token)], tool="handoff",
                           tool_args={"handoff_id": "fixture-next-ticket"})
                if (ROOT / "ticket-final-acceptance").exists():
                    tools_http(entry, [("finish before ACP response", token)], tool="finish_ticket_batch", tool_args={},
                               call_prefix="final-acceptance")
                if (ROOT / "ticket-review").exists():
                    tools_http(entry, [("start Vera review before ACP response", token)], tool="ask", tool_args={
                        "name": "Vera", "purpose": "ticket_review", "request": "Fixture review awaits release",
                    })
                text("Waiting for the receiving ACP response")
                outcome = ROOT / "ticket-opening-outcome"
                if (ROOT / "ticket-handoff-finish-opening").exists():
                    if outcome.exists() and outcome.read_text() == "reject":
                        send(id=identifier, error={"code": -32000, "message": "Workspace unavailable"})
                        active = None
                        continue
                    send(id=identifier, result={"stopReason": "end_turn"})
                    active = None
                continue
            elif "[agent-reply:" in prompt and (ROOT / "ticket-stop-return").exists():
                text("Waiting for Stop on the returned review", session=params["sessionId"])
                continue
            elif "Fixture managed child details" in prompt:
                assert subagents
                child = "vera-native-child"
                update("subagent_update", sessionId=child, title="Vera native child", state={"state": "running"})
                text("Vera isolated child text", session=child)
                session_update(child, "tool_call", toolCallId="vera-child-tool", name="inspect", kind="read",
                               status="completed", rawOutput="Vera isolated tool result")
                session_update(child, "session_message", messageId="vera-child-message", senderSessionId=child,
                               recipientSessionId=params["sessionId"],
                               content=[{"type": "text", "text": "Vera isolated communication"}])
                update("subagent_update", sessionId=child, state={"state": "idle", "stopReason": "end_turn"})
                text("Vera original root answer", session=params["sessionId"])
            elif "Fixture review awaits release" in prompt:
                text("" if (ROOT / "ticket-vera-empty").exists() else "Independent review complete",
                     session=params["sessionId"])
                if (ROOT / "ticket-vera-unproven").exists():
                    update("tool_call", toolCallId="review-check", name="inspect", kind="read", status="completed")
                if (ROOT / "ticket-vera-overlap").exists():
                    token = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                    bg = next(entry for entry in entries if entry["name"] == "bg")
                    tools_http(bg, [("review opening", token)], tool="list", tool_args={}, observe=False)
                    steering_root = identifier
                    steering_mode = "tail-rejected" if (ROOT / "ticket-vera-rejected-steer").exists() else "review-overlap"
                    (ROOT / "ticket-vera-steer-ready").touch()
                    continue
                threading.Thread(target=wait_for_file, args=("ticket-release-vera", lambda rpc=identifier: send(
                    id=rpc, result={"stopReason": "end_turn"},
                )), daemon=True).start()
                continue
            elif prompt == "fixture discovery stream":
                text("Streaming first")
                threading.Thread(target=release_steering, args=(lambda: text("Streaming during discovery"),), daemon=True).start()
                continue
            elif prompt in ("fixture permission", "fixture repeated permission", "fixture unknown request"):
                replay_permission = prompt == "fixture repeated permission"
                method = "session/unknown" if prompt == "fixture unknown request" else "session/request_permission"
                send(id=12, method=method, params={"sessionId": SESSION})
                continue
            elif prompt in {"fixture background with observation", "fixture background without observation"}:
                token = next(match[1] for part in params["prompt"]
                             if (match := re.search(r"octopus_input_token=([0-9a-f]+)", part["text"])))
                entry = next(entry for entry in entries if entry["name"] == "bg")
                tools_http(entry, [("original background", token)], observe="without" not in prompt)
                text("Background submitted")
            elif prompt in ("fixture tools", "fixture probe tools", "fixture old tools", "fixture ask", "fixture delegation",
                            "fixture delegation without observation", "fixture delegation follow-up",
                            "fixture delegation follow-up without observation"):
                token = next((match[1] for part in params["prompt"]
                              if (match := re.search(r"octopus_input_token=([0-9a-f]+)", part["text"]))), None)
                namespace = {entry["name"]: entry for entry in entries}
                if prompt == "fixture ask":
                    tools_http(namespace["ask"], [("ask", token)], tool="user",
                               tool_args={"questions": [{"question": "Fixture answer?"}]})
                elif prompt.startswith("fixture delegation follow-up"):
                    tools_http(namespace["ask_agent"], [("continue delegation", token)], tool="ask", tool_args={
                        "delegation_id": (ROOT / "previous-delegation").read_text(), "request": "Fixture second round",
                    }, call_prefix="delegation-follow-up", observe="without" not in prompt)
                elif prompt.startswith("fixture delegation"):
                    tools_http(namespace["ask_agent"], [("delegate", token)], tool="ask", wrapped=True, observe="without" not in prompt,
                               tool_args={"name": "Fixture helper", "request": "Respond briefly from the fixture."})
                    if "without" not in prompt:
                        update("tool_call_update", toolCallId="tool-3", content=[])
                else:
                    calls = [("old missing token", None), ("old token", "0" * 48)]
                    previous = ROOT / "resume-fixture-challenge"
                    if previous.exists():
                        calls.append(("original issued token", previous.read_text()))
                        previous.unlink()
                    if prompt == "fixture tools":
                        assert token is not None
                    if prompt in ("fixture tools", "fixture probe tools"):
                        calls.append(("current tool", token))
                    elif token is not None:
                        calls.append(("old action with new token", token))
                    tools_http(namespace["bg"], calls)
                text("Tool checks finished")
            else:
                text("Visible reasoning", thought=True)
                if (ROOT / "non-string-prompt-update").exists():
                    update([])
                text("Hello ")
                text("again" if opening == "session/resume" else "from Antigravity")
            if "Replacement question" in prompt and (ROOT / "private-compaction-replay").exists():
                update("compaction_update", compactionId="before-private-load", status="in_progress",
                       summary=[{"type": "text", "text": "password="}])
            send(id=identifier, result={"stopReason": "end_turn"})
            active = None
        elif method == "session/cancel":
            assert identifier is None
            if parent_cancel_fixture and params["sessionId"] == SESSION:
                update("subagent_update", sessionId="parent-awaited", state={"state": "idle", "stopReason": "cancelled"})
                send(id=active, result={"stopReason": "cancelled"})
                active = None
                send(id=143, method="session/request_permission", params={"sessionId": "parent-independent"})
                continue
            if child_cancel_fixture and params["sessionId"] == "cancellable":
                update("subagent_update", sessionId="cancellable", state={"state": "idle", "stopReason": "cancelled"})
                session_update("untouchable", "agent_message_chunk", content={"type": "text", "text": "Sibling continued"})
                update("subagent_update", sessionId="untouchable", state={"state": "idle", "stopReason": "end_turn"})
                send(id=active, result={"stopReason": "end_turn"})
                active = None
                continue
            if retirement_requests:
                send(id=140, method="session/request_permission", params={"sessionId": SESSION})
                if (ROOT / "no-close-capability").exists():
                    send(id=141, method="elicitation/create", params={"sessionId": "retirement-child"})
            if steering_root is not None:
                if steering_mode == "tail-authorization-eof":
                    return
                if steering_mode == "tail-rejected-stop":
                    send(id=steering_root, result={"stopReason": "end_turn"})
                    for rpc in steers:
                        send(id=rpc, error={"code": -32601, "message": "Method not found"})
                    steering_root = active = None
                    continue
                if steering_mode not in {"lost", "stop-missing"}:
                    send(id=steering_root, result={"stopReason": "cancelled"})
                if steering_mode != "stop-missing":
                    for index, rpc in enumerate(steers):
                        send(id=rpc, result={"stopReason": "end_turn" if index % 2 else "cancelled"})
                steering_root = None
                active = None
            elif active is not None:
                send(id=active, result={"stopReason": "cancelled"})
                active = None
        elif method == "session/load":
            trace(load_cwd=params["cwd"], process_cwd=os.getcwd())
            assert params["sessionId"] == SESSION
            if (ROOT / "hold-load-response").exists():
                continue
            if (ROOT / "refuse-load").exists():
                send(id=identifier, error={"code": -32002, "message": "Fixture history could not be loaded"})
                continue
            assert first_prompt is not None
            scenario_file = ROOT / "replay-scenario"
            scenario = scenario_file.read_text() if scenario_file.exists() else ""
            blocks = first_prompt
            if scenario == "prewrite":
                blocks = []
            elif scenario == "truncated":
                blocks = [{**first_prompt[0], "text": first_prompt[0]["text"][:-1]}, *first_prompt[1:]]
            elif scenario == "adjacent-user":
                body = first_prompt[0]["text"]
                blocks = [{"type": "text", "text": part} for part in (body[:-1], body[-1:])] + first_prompt[1:]
            for block in blocks:
                update("user_message_chunk", content=block)
            private_compaction = compaction and (ROOT / "private-compaction-replay").exists()
            if private_compaction:
                trace(private_compaction_replay=True)
                update("compaction_update", compactionId="install-compaction", status="completed",
                       summary=[{"type": "text", "text": "Only private installation compaction"}])
                update("compaction_summary_chunk", compactionId="install-compaction",
                       content={"type": "text", "text": "Only private installation compaction chunk"})
            if scenario == "invalid-boundary":
                update("agent_message_chunk")
            elif scenario != "compaction-only":
                text("Fixture replay must stay private")
            if historical_command_load:
                update("tool_call", toolCallId="historical-command", name="command_status", status="completed",
                       rawOutput={"command_id": "late-command-id", "exit_code": 31})
            if scenario != "compaction-only":
                update("tool_call", toolCallId="historical-tool", name="historical-tool", kind="edit")
            if scenario == "invalid-after-boundary":
                update("tool_call_update", status="completed")
            replay_session = {} if scenario == "missing-id" else {"sessionId": "other" if scenario == "wrong-id" else SESSION}
            payload = {**replay_session, "configOptions": config}
            if private_load_child:
                if not (ROOT / "private-close-child-tail").exists():
                    update("subagent_update", sessionId="install-child", state={"state": "running"}, capabilities={"cancel": {}})
                if (ROOT / "new-child-after-load").exists():
                    update("subagent_update", sessionId="loaded-parent")
                    session_update("loaded-parent", "subagent_update", sessionId="loaded-leaf")
            if (ROOT / "load-child-history").exists():
                assert subagents
                update("subagent_update", sessionId="historical-child", title="Historical child",
                       state={"state": "running"}, capabilities={"cancel": {}})
                session_update("historical-child", "agent_message_chunk",
                               content={"type": "text", "text": "Historical helper output"})
                load_waiting_for_reply = (identifier, payload)
                send(id=146, method="session/request_permission", params={"sessionId": "historical-child"})
            else:
                replay_context_usage = (ROOT / "replay-context-usage").exists()
                if replay_context_usage:
                    update("usage_update", used=9892, size=1048576)
                send(id=identifier, result=payload)
                if private_compaction:
                    update("compaction_summary_chunk", compactionId="install-compaction",
                           content={"type": "text", "text": "Only private installation compaction late chunk"})
                if replay_context_usage:
                    update("usage_update", used=9892, size=1048576)
                if private_load_child and (ROOT / "current-label-after-load").exists():
                    update("subagent_update", sessionId="install-child", title="Current", description=None,
                           state={"state": "idle", "stopReason": "end_turn"})
                if private_load_child and (ROOT / "new-child-after-load").exists():
                    body = ("auth" if (ROOT / "pending-child-after-load").exists() else "Current output after load.")
                    session_update("loaded-leaf", "agent_message_chunk",
                                   content={"type": "text", "text": body})
        elif method == "session/close":
            closes_opening = first_prompt and "Replacement question" in first_prompt[0]["text"] and (
                ROOT / "private-compaction-replay").exists()
            if closes_opening:
                update("compaction_summary_chunk", compactionId="before-private-load",
                       content={"type": "text", "text": "synthetic-close-continuation\nLive compaction while closing"})
                update("compaction_update", compactionId="before-private-load", status="completed")
            if late_command_at_close:
                late_command_at_close = False
                update("tool_call_update", toolCallId="late-command",
                       rawOutput={"exit_code": 9, "output": "Late exit while closing"})
            if compaction_at_close:
                assert compaction
                text("\napi_k")
                update("compaction_update", compactionId="closing", status="completed",
                       summary=[{"type": "text", "text": "Replacement while closing"}])
                update("compaction_summary_chunk", compactionId="closing",
                       content={"type": "text", "text": " with final tail api_k"})
            if private_close_form:
                private_close_form = False
                close_waiting_for_reply = identifier
                send(id=147, method="elicitation/create", params={"sessionId": "install-child"})
                continue
            if retirement_requests:
                close_waiting_for_reply = identifier
                send(id=141, method="elicitation/create", params={"sessionId": "retirement-child"})
                continue
            if late_child_tool:
                session_update("first-child", "tool_call_update", toolCallId="shared-call", rawOutput="late first detail")
                session_update(SESSION, "tool_call_update", toolCallId="shared-call", rawOutput="late root detail")
                update("session_message", messageId="closing-note",
                       content=[{"type": "text", "text": "Root communication while closing."}])
                if (ROOT / "credential-split-at-answer").exists():
                    text("fake-fixture-credential\nSafe suffix.")
                else:
                    text("Root progress after the answer.")
            if not entries and (ROOT / "stall-probe-close").exists():
                threading.Event().wait()
            scenario_file = ROOT / "replay-scenario"
            if first_prompt and scenario_file.exists() and scenario_file.read_text() == "prewrite":
                for block in first_prompt:
                    update("user_message_chunk", content=block)
                text("Fixture replay must stay private")
            send(id=identifier, result={})
            if compaction_at_close:
                update("compaction_summary_chunk", compactionId="closing",
                       content={"type": "text", "text": "Unexpected post-close summary"})
            if closes_opening:
                update("compaction_summary_chunk", compactionId="before-private-load",
                       content={"type": "text", "text": "Only private installation compaction after close"})


def models():
    trace(method="models")
    print(json.dumps({"response": "fixture-low\tFixture (Light)\nfixture-alt\tAlternative"}))


def main(*, offline_ui=False):
    if sys.argv[1:] == ["--worker"]:
        time.sleep(30)
    elif sys.argv[1:] == ["--version"]:
        print("1.5.20")
    elif sys.argv[1:] == ["--output-format", "json", "models"]:
        models()
    else:
        serve(offline_ui=offline_ui)


if __name__ == "__main__":
    main()
