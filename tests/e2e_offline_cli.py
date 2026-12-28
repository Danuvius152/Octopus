"""Deterministic JSONL producer; no tools, network, credentials or model.

Only the pure-UI test entrypoint uses this program. It exercises the real
HarnessRun readers, session turn engine, WS broadcasts and durable messages.
"""

import json
import os
import sys
import uuid

if (reply := os.environ.get("OCTOPUS_E2E_ONESHOT_REPLY")) is not None:
    print(reply, flush=True)
    raise SystemExit(0)

if os.environ.get("OCTOPUS_E2E_CLAUDE"):
    session = str(uuid.uuid4())
    for line in sys.stdin:
        opening = json.loads(line)
        source = {"session_id": session, "user_message_uuid": opening["uuid"]}
        print(json.dumps({"type": "system", "subtype": "init", "session_id": session, "model": "offline"}))
        if opening["message"]["content"] == "children":
            calls = [{"type": "tool_use", "name": "Agent", "id": f"agent-{i}", "input": {}} for i in range(5)]
            print(json.dumps({**source, "type": "assistant", "message": {"id": "calls", "role": "assistant", "content": calls}}))
            for i in range(5):
                print(json.dumps({"type": "system", "subtype": "task_started", "session_id": session,
                                  "task_id": str(i), "tool_use_id": f"agent-{i}"}))
            print(json.dumps({"type": "system", "subtype": "task_notification", "session_id": session,
                              "task_id": "0", "status": "completed", "summary": "First child finished"}))
        if opening["message"]["content"] == "steps":
            for i, name in enumerate(("Read", "Glob", "Grep")):
                call = f"step-{i}"
                blocks = [{"type": "thinking", "thinking": "Private fixture thought"}] if i else []
                blocks.append({"type": "tool_use", "name": name, "id": call, "input": {"file_path": "/notes"}})
                print(json.dumps({**source, "type": "assistant", "parent_tool_use_id": None,
                                  "message": {"id": call, "role": "assistant", "content": blocks}}))
                print(json.dumps({"type": "user", "session_id": session, "message": {"content": [
                    {"type": "tool_result", "tool_use_id": call, "content": f"Passage {i}"}]}}))
        answer = "Offline UI execution complete."
        print(json.dumps({**source, "type": "assistant", "message": {"role": "assistant", "id": opening["uuid"],
                          "content": [{"type": "text", "text": answer}]}}))
        print(json.dumps({**source, "type": "result", "subtype": "success", "is_error": False, "result": answer}), flush=True)
    raise SystemExit(0)

for event in [
    {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "text", "text": "Offline UI execution complete."},
    ]}},
    {"type": "result", "subtype": "success", "is_error": False,
     "duration_ms": 1, "num_turns": 1, "total_cost_usd": 0},
]:
    print(json.dumps(event), flush=True)
