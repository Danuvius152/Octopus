"""ACP peer calibrated to AGY 1.5.20 Phase A; runs no model."""

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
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
    send(method="session/update", params={"sessionId": SESSION, "update": {"sessionUpdate": update_type, **fields}})


def text(message, *, thought=False):
    update("agent_thought_chunk" if thought else "agent_message_chunk", content={"type": "text", "text": message})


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
            config[0]["currentValue"] = "drifted"
            update("config_option_update", configOptions=config)
            return
        time.sleep(.01)


def tools_http(entry, calls, *, tool="run", tool_args=None, wrapped=False, observe=True):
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
            call_id = f"tool-{index}"
            if observe:
                update("tool_call", toolCallId=call_id, name=name, rawInput=raw_input, kind="other", status="in_progress")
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
    assert sys.argv[1:] == ["acp", "--process-per-session", "--dangerously-skip-permissions"]
    model = {"id": "model", "type": "select", "currentValue": "fixture", "options": [
        {"value": "fixture", "name": "Fixture"},
        {"value": "fixture-alt", "name": "Alternative"},
        {"value": "fixture-next", "name": "Next"},
        {"value": "different-model", "name": "Different"},
    ]}
    thought = {"id": "thought_level", "type": "select", "currentValue": "low", "options": [
        {"value": "low", "name": "Light"}, {"value": "high", "name": "Deep"},
    ]}
    config = [model, thought]
    opening, active, entries = "", None, []
    first_prompt = None
    steering_root, steering_mode = None, ""
    steers = []
    for line in sys.stdin:
        frame = json.loads(line)
        assert frame["jsonrpc"] == "2.0"
        method, identifier, params = frame.get("method"), frame.get("id"), frame.get("params", {})
        trace(method=method, response=frame.get("result") if method is None else None,
              code=frame.get("error", {}).get("code"), session=params.get("sessionId"))
        if method is None:
            if identifier == 99:
                trace(config_update_seen=True)
            if frame.get("result", {}).get("outcome", {}).get("outcome") == "cancelled" and active is not None:
                text("Permission was declined")
                send(id=active, result={"stopReason": "end_turn"})
                active = None
            continue
        if method == "initialize":
            if (ROOT / "stall-initialize").exists():
                threading.Event().wait()
            assert params["clientInfo"]["name"] == "octopus" and params["protocolVersion"] == 1
            if (ROOT / "block-initialize").exists():
                trace(waiting_for_initialize=True)
                release_steering(lambda: None)
            send(id=identifier, result={"protocolVersion": 1, "agentCapabilities": {
                "mcpCapabilities": {"http": True}, "sessionCapabilities": {"resume": {}, "close": {}},
                "_meta": {"antigravity": {"systemPrompt": {"append": True}}},
            }})
        elif method in ("session/new", "session/resume"):
            opening = method
            entries = params["mcpServers"]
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
            if params["cwd"] == "/proc/self/cwd":
                trace(discovery_cwd=str(Path(params["cwd"]).resolve()))
            if entries:
                assert isinstance(params["_meta"]["antigravity"]["systemPrompt"]["append"], str)
            elif params["cwd"] == "/proc/self/cwd" and (ROOT / "block-discovery").exists():
                trace(waiting_for_discovery=True)
                for _ in range(500):
                    if (ROOT / "release-discovery").exists():
                        break
                    time.sleep(.01)
            trace(names=[entry["name"] for entry in entries])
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
                send(id=identifier, result={**session, "configOptions": config,
                     "_meta": {"antigravity": {"tier": {"id": "fixture-plan", "name": "Fixture subscription"}}}})
                if (ROOT / "advertise-compact").exists():
                    update("available_commands_update", availableCommands=[
                        {"name": "compact", "description": "Compact the session context"},
                    ])
                if (ROOT / "config-drift").exists():
                    config[0]["currentValue"] = "drifted"
                    update("config_option_update", configOptions=config)
                    send(id=99, method="session/request_permission", params={"sessionId": SESSION})
                if (ROOT / "drift-before-prompt").exists():
                    threading.Thread(target=drift_before_prompt, args=(config,), daemon=True).start()
        elif method == "session/set_config_option":
            if params["configId"] == "model" and (ROOT / "refuse-model-change").exists():
                send(id=identifier, result={"configOptions": config})
                continue
            for choice in config:
                if choice["id"] == params["configId"]:
                    choice["currentValue"] = params["value"]
            config[:] = [model] if model["currentValue"] == "fixture-alt" else [model, thought]
            update("config_option_update", configOptions=config)
            snapshot = [model, {}] if (ROOT / "incomplete-options").exists() else config
            send(id=identifier, result={"configOptions": snapshot})
        elif method == "session/prompt":
            active = identifier
            prompt = params["prompt"][0]["text"]
            if first_prompt is None:
                first_prompt = params["prompt"]
            trace(prompt=prompt, model=model["currentValue"], effort=thought["currentValue"] if thought in config else None,
                  rpc=identifier)
            if offline_ui:
                if prompt.split("\n", 1)[0] == "fixture hold browser turn":
                    text("Waiting for browser Stop")
                    continue
                effort = thought["currentValue"] if thought in config else "no thought control"
                text(f"Fixture applied {model['currentValue']} / {effort}.")
            elif prompt == "fixture rewind files":
                rewind_file_tools()
            elif prompt in ("fixture unfinished edit", "fixture unfinished edit with long ID"):
                call_id = "x" * (65 * 1024) if prompt.endswith("long ID") else "unfinished-edit"
                update("tool_call", toolCallId=call_id, name="fixture_edit", kind="edit", status="in_progress")
                for _ in range(2):
                    update("tool_call_update", toolCallId=call_id,
                           locations=[{"path": str(ROOT.resolve() / "unfinished.txt")}])
            elif prompt == "fixture context usage":
                text("Ordinary model reply")
                update("usage_update", used=15233, size=1000000)
                send(id=identifier, result={"stopReason": "end_turn", "usage": {"totalTokens": 59443}})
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
                if steering_mode.startswith("marked"):
                    token = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1]
                    bg = next(entry for entry in entries if entry["name"] == "bg")
                    tools_http(bg, [("primary marker", token)], tool="list", tool_args={}, observe=False)
                    steering_mode = steering_mode.removeprefix("marked").strip()
                text("Ready for steering")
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
                if steering_mode in {"lost", "eof", "stop-missing"}:
                    send(id=steering_root, result={"stopReason": "end_turn"})
                    if steering_mode == "stop-missing":
                        update("tool_call", toolCallId="after-main-response", name="inspect",
                               kind="other", status="completed")
                    else:
                        text("Main answered without a steer response")
                    if steering_mode == "eof":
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
            elif prompt == "fixture executor conflict":
                text('\n⚠ failed to construct executor: tool name conflict: multiple tools resolved with name "mcp_phase_key_tool"\n')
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
            elif prompt in {"fixture prefix at EOF", "fixture prefix at Stop", "fixture prefix at error",
                            "fixture prefix at limit"}:
                prefix = re.search(r"octopus_input_token=([0-9a-f]+)", params["prompt"][1]["text"])[1][:32]
                (ROOT / "fixture-prefix").write_text(prefix)
                text("Visible before interruption " + prefix)
                if prompt == "fixture prefix at EOF":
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
            elif prompt == "fixture slow response":
                text("The prompt is active")
                time.sleep(.7)
            elif prompt == "fixture native task":
                update("tool_call", toolCallId="native-helper", name="run_subagent", kind="execute", status="in_progress",
                       locations=[{"path": "/worktree/demo"}], content=[{"type": "content", "content": {"type": "text", "text": "Working"}}])
                update("tool_call_update", toolCallId="native-helper", status="completed", rawOutput="Helper launched")
                update("tool_call", toolCallId="native-bg", name="run_command", kind="execute", status="in_progress")
                update("tool_call_update", toolCallId="native-bg", status="completed", rawOutput={"command_id": "native-command"})
                text("Native observations only")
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
                pointers = {"spec": "spec.md", "accepted_ticket": "A.md", "candidate": "fixed-A", "next_work": "B.md"}
                if (ROOT / "ticket-final-acceptance").exists():
                    pointers["next_phase"] = "final_acceptance"
                tools_http(entry, [("register handoff intent", token)], tool="handoff",
                           tool_args={"handoff_id": "fixture-next-ticket", "pointers": pointers})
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
                    tools_http(entry, [("finish before ACP response", token)], tool="finish_ticket_batch", tool_args={})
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
            elif "Fixture review awaits release" in prompt:
                text("Independent review complete")
                threading.Thread(target=wait_for_file, args=("ticket-release-vera", lambda rpc=identifier: send(
                    id=rpc, result={"stopReason": "end_turn"},
                )), daemon=True).start()
                continue
            elif prompt == "fixture discovery stream":
                text("Streaming first")
                threading.Thread(target=release_steering, args=(lambda: text("Streaming during discovery"),), daemon=True).start()
                continue
            elif prompt in ("fixture permission", "fixture unknown request"):
                method = "session/request_permission" if prompt == "fixture permission" else "session/unknown"
                send(id=12, method=method, params={"sessionId": SESSION})
                continue
            elif prompt in ("fixture tools", "fixture old tools", "fixture ask", "fixture delegation"):
                token = next((match[1] for part in params["prompt"]
                              if (match := re.search(r"octopus_input_token=([0-9a-f]+)", part["text"]))), None)
                namespace = {entry["name"]: entry for entry in entries}
                if prompt == "fixture ask":
                    tools_http(namespace["ask"], [("ask", token)], tool="user",
                               tool_args={"questions": [{"question": "Fixture answer?"}]})
                elif prompt == "fixture delegation":
                    tools_http(namespace["ask_agent"], [("delegate", token)], tool="ask", wrapped=True,
                               tool_args={"name": "Fixture helper", "request": "Respond briefly from the fixture."})
                else:
                    calls = [("old missing token", None), ("old token", "0" * 48)]
                    if prompt == "fixture tools":
                        assert token is not None
                        calls.append(("current tool", token))
                    elif token is not None:
                        calls.append(("old action with new token", token))
                    tools_http(namespace["bg"], calls)
                text("Tool checks finished")
            else:
                text("Visible reasoning", thought=True)
                text("Hello ")
                text("again" if opening == "session/resume" else "from Antigravity")
            send(id=identifier, result={"stopReason": "end_turn"})
            active = None
        elif method == "session/cancel":
            assert identifier is None
            if steering_root is not None:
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
            if scenario == "invalid-boundary":
                update("agent_message_chunk")
            else:
                text("Fixture replay must stay private")
            update("tool_call", toolCallId="historical-tool", name="historical-tool", kind="edit")
            if scenario == "invalid-after-boundary":
                update("tool_call_update", status="completed")
            replay_session = {} if scenario == "missing-id" else {"sessionId": "other" if scenario == "wrong-id" else SESSION}
            send(id=identifier, result={**replay_session, "configOptions": config})
        elif method == "session/close":
            scenario_file = ROOT / "replay-scenario"
            if first_prompt and scenario_file.exists() and scenario_file.read_text() == "prewrite":
                for block in first_prompt:
                    update("user_message_chunk", content=block)
                text("Fixture replay must stay private")
            send(id=identifier, result={})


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
