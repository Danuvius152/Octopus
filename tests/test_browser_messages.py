"""Owned browser representations and full records share one original transcript."""

import asyncio
import copy
import json
import time
import tracemalloc
from pathlib import Path

import pytest

from tests.accounts import create_account
from tests.browser_message_samples import control_sample, message_array_bytes
from tests.fake_run import FakeRunBase, model_run_factory
from tests.message_export_runtime import export_runtime as export_runtime
from tests.websocket_client import connection, frame

CONTROL_SAMPLES = Path(__file__).parents[1] / "web/src/lib/browserProjectionReplay.json"


@pytest.mark.parametrize(("backend", "subject"), [
    ("codex", "root"), ("codex", "child"), ("codex", "idle"), ("codex", "incomplete"), ("codex", "rejected"),
    ("codex", "large-item"), ("codex", "large-thread"), ("codex", "large-body"),
    ("claude-code", "root"), ("antigravity-cli", "root"),
    ("antigravity-cli", "child"), ("claude-code", "rejected"),
])
async def test_hidden_records_prove_only_the_saved_position_on_socket_and_http(
    export_runtime, monkeypatch, request, backend, subject,
):
    from server.harness import HarnessEvent
    from server.harness.codex_items import item_events
    from server.harness.events import SubagentUpdate
    from server.runtime_records import AcpRecordSource, NativeWorkRef

    db, manager, session, client, _, _ = export_runtime
    session.backend = backend
    await db.update_session_field(session.id, backend=backend)
    progress = backend == "antigravity-cli"
    reject = subject == "rejected"
    child_identity = {"request_id": "r", "attempt_id": "a", "native": {
        "thread_id": "child", "turn_id": "step", "root_thread_id": "root", "root_turn_id": "turn"}}
    kind, role = ("tool_progress", "tool") if progress else ("thinking", "assistant")
    if reject:
        async with db.transaction(write=True) as tx:
            await tx.execute("CREATE TRIGGER reject_hidden BEFORE INSERT ON messages "
                             "WHEN NEW.type = 'thinking' BEGIN SELECT RAISE(ABORT, 'refused'); END")

    class Run(FakeRunBase):
        async def _start(self, *args, **kwargs):
            pass

        async def _stream(self):
            if progress:
                source = AcpRecordSource(kind="acp", session_id=subject, root_session_id="root")
                work = NativeWorkRef(card_id="helper") if subject == "child" else None
                if work:
                    yield HarnessEvent(type="subagent", observation_source=source, observation_work=work,
                        subagent=SubagentUpdate(task_id=subject, card_id=work.card_id, status="unknown"))
                yield HarnessEvent(type="tool_use", tool_name="read_file", tool_use_id="read", tool_call_id="call",
                    observation_source=source, observation_work=work, tool_input={"_acp": {"version": 1, "kind": "read"}})
                yield HarnessEvent(type="tool_progress", tool_name="read_file", tool_use_id="read", tool_call_id="call",
                    observation_source=source, observation_work=work,
                    tool_input={"_acp": {"kind": "read", "observed_paths": ["private-path"]}})
            elif backend == "codex":
                item_id = "i" * (80 * 1024) if subject == "large-item" else "reason"
                body = "private-body" * (8000 if subject == "large-body" else 1)
                reasoning = item_events("item/completed", {"item": {"id": item_id, "type": "reasoning",
                    "summary": ["private-summary"], "content": [body]}}).events[0]
                if subject != "root":
                    reasoning.runtime_metadata = {**child_identity, "native": {
                        **child_identity["native"], "item_id": item_id}}
                if subject == "large-thread":
                    reasoning.runtime_metadata["native"]["thread_id"] = "t" * (300 * 1024)
                if subject == "incomplete":
                    reasoning.runtime_metadata["native"]["turn_id"] = ""
                if subject == "idle":
                    await self._notify_idle_event(reasoning)
                else:
                    yield reasoning
            else:
                yield HarnessEvent(type="thinking_delta", content="private-draft")
                yield HarnessEvent(type="thinking", content="private-body")
            yield HarnessEvent(type="result")

    monkeypatch.setattr(manager, "_make_run", model_run_factory(lambda *args, **kwargs: Run()))
    async with connection(manager, client.headers["Authorization"].removeprefix("Bearer ")) as browser:
        receipt = await manager.start_message(session.id, "Read two files")
        completion = await asyncio.wait_for(receipt.wait(), 5)
        if reject:
            # A failed writer can exit without a terminal frame. Drain the
            # socket through a later notification after its receipt settles.
            assert completion.state == "unavailable"
            await manager._broadcast({"type": "notice", "session_id": session.id, "content": "After rejection"})
        events = []
        while not events or events[-1]["type"] != ("notice" if reject else "result"):
            events.append(await frame(browser[1]))
    assert "private-" not in json.dumps(events)
    base = f"/api/sessions/{session.id}"
    response = await client.get(base)
    assert response.status_code == 200, response.text
    if reject:
        assert all(e["type"] != "hidden_record" for e in events)
        assert all(row["type"] != kind for row in response.json()["messages"])
        return
    raw, = [row for row in response.json()["messages"] if row["type"] == kind]
    assert "private-" in json.dumps(raw)
    seq = raw["seq"]
    if subject == "incomplete":
        assert not any(e.get("seq") == seq for e in events)
        return
    if subject in {"large-item", "large-thread"}:
        event, = [e for e in events if e.get("seq") == seq]
        history = (await client.get(f"{base}?view=browser")).json()["messages"]
        notice, = [row for row in history if row["seq"] == seq]
        assert notice["type"] == "notice" and notice["identity_unavailable"]
        assert event["type"] == "browser_unavailable" and event["identity_unavailable"]
        assert event["detail_ref"] == notice["detail_ref"] == f"{base}/messages/{seq}"
        assert "runtime_metadata" not in event and "private-" not in json.dumps(notice)
        full = (await client.get(event["detail_ref"] + "?view=browser")).json()
        assert full == raw
        # Both oversized identities have the same public fallback. Normalize
        # the original IDs only after verifying the entire saved response.
        full["created_at"] = "2026-12-30T00:00:00Z"
        full["runtime_metadata"]["native"].update(thread_id="child", item_id="reason")
        full["tool_input"]["native_item"]["id"] = "reason"
        stable_ref = f"/api/sessions/s/messages/{seq}"
        _check_position_sample(request, "child_thinking_unavailable", {
            "event": {**event, "session_id": "s", "detail_ref": stable_ref},
            "message": {**notice, "detail_ref": stable_ref}, "full": full,
        })
        return
    if backend == "codex" and subject in {"child", "idle", "large-body"}:
        proof, = [e for e in events if e.get("seq") == seq]
        assert proof == {"type": "hidden_record", "session_id": session.id, "seq": seq,
                         "record_type": "thinking", "role": "assistant", "runtime_metadata": child_identity}
        history = (await client.get(f"{base}?view=browser")).json()["messages"]
        saved, = [row for row in history if row["seq"] == seq]
        assert saved["runtime_metadata"]["native"]["thread_id"] == "child"
        page = await client.get(f"{base}/native-details/{seq}?view=browser")
        assert page.status_code == 200, page.text
        native = page.json()
        child, = native["messages"]
        assert child == saved and child["seq"] == seq and "private-body" in child["content"]
        if subject == "large-body":
            assert child["body_state"] == "preview" and len(child["content"]) < len(raw["content"])
            return
        child["created_at"] = "2026-12-30T00:00:00Z"
        child["detail_ref"] = child["detail_ref"].replace(session.id, "s")
        _check_position_sample(request, "child_thinking", {
            "event": {**proof, "session_id": "s"}, "native": native,
        })
        return
    assert [e for e in events if e.get("seq") == seq] == [
        {"type": "hidden_record", "session_id": session.id, "seq": seq, "record_type": kind, "role": role}]
    for url in (f"{base}?view=browser", f"{base}/messages?before_seq={seq + 1}&view=browser"):
        row, = [m for m in (await client.get(url)).json()["messages"] if m["seq"] == seq]
        assert (row["type"], row["role"], row["body_state"]) == (kind, role, "inline")
        assert all(row.get(key) is None for key in ("content", "tool_input", "runtime_metadata", "detail_ref"))
        assert "private-" not in json.dumps(row)
    event, = [e for e in events if e["type"] == "hidden_record"]
    if subject == "child":
        assert raw["runtime_metadata"]["record"]["work"]["card_id"] == "helper"
        return
    _check_position_sample(request, kind, {"event": {**event, "session_id": "s"}, "message": row})


def _check_position_sample(request, kind, sample):
    samples = json.loads(CONTROL_SAMPLES.read_text())
    if request.config.getoption("--update-ws-fixtures"):
        samples[kind] = sample
        CONTROL_SAMPLES.write_text(json.dumps(samples, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    assert samples[kind] == sample


async def test_native_child_thinking_remains_readable_in_browser_details(export_runtime):
    db, _, session, client, _, _ = export_runtime
    identity = {"request_id": "r", "attempt_id": "a", "native": {
        "thread_id": "child", "turn_id": "step", "root_thread_id": "root", "root_turn_id": "turn"}}
    await db.append_message(session.id, 0, "system", "native_subagent", None, runtime_metadata=identity,
        tool_input={"task_id": "child", "card_id": "card", "native_thread_id": "child", "native_turn_id": "step",
                    "status": "completed"})
    await db.append_message(session.id, 1, "assistant", "thinking", "Child reasoning", runtime_metadata=identity)
    response = await client.get(f"/api/sessions/{session.id}/native-details/0?view=browser")
    child, = response.json()["messages"]
    assert (child["seq"], child["type"], child["content"]) == (1, "thinking", "Child reasoning")


@pytest.mark.parametrize("location", ["current", "prior"])
def test_bulk_acp_form_replies_preserve_terminal_preview_and_saved_detail(location):
    from server.browser_messages import (
        MESSAGE_BYTES,
        event_view,
        message_view,
        record_view,
    )
    from server.models import MessageContent, MessageRole
    from server.runtime_records import NativeResponseEvidence

    session = "form-session"
    replies = [
        {"attempt_id": "attempt", "connection_generation": "generation", "session_id": "root",
         "rpc_id": f"form-{index}", "rpc_key": f"{index:064x}", "method": "elicitation/create",
         "local_choice": "unsupported", "protocol_action": "cancel", "delivery": "drained",
         "reason": "unsupported_schema"}
        for index in range(300)
    ]
    evidence = {"version": 1, location: replies if location == "current" else [
        {"request_id": "request", "attempt_id": "attempt", "replies": replies},
    ]}
    NativeResponseEvidence.model_validate(evidence)
    content = {"status": "success", "request_id": "request"}
    inputs = {"native_response_evidence": evidence}
    saved = MessageContent(role=MessageRole.system, type="result", seq=0, content=content, tool_input=inputs)

    base = f"/api/sessions/{session}"
    preview = message_view(session, saved).model_dump()
    assert preview["type"] == "result" and preview["content"] == content
    assert preview["body_state"] == "preview" and preview["detail_ref"] == f"{base}/messages/0"
    assert preview["tool_input"]["form_replies_deferred"] is True
    assert len(json.dumps(preview).encode()) < MESSAGE_BYTES
    event = event_view({"type": "result", "terminal": True, "seq": 0, "session_id": session,
                        "content": content, "tool_input": inputs})
    assert event["type"] == "result" and event["terminal"]
    assert event["tool_input"]["form_replies_deferred"] is True
    detail = record_view(saved)
    assert detail.type == "result" and detail.tool_input == inputs


def test_unversioned_reply_extension_keeps_its_legacy_browser_projection():
    from server.browser_messages import message_view, record_view
    from server.models import MessageContent, MessageRole

    extension = {"current": [{"method": "elicitation/create", "other": "x" * 70_000}], "prior": []}
    saved = MessageContent(role=MessageRole.system, type="result", seq=0, content={"status": "success"},
                           tool_input={"native_response_evidence": extension})
    preview = message_view("form-session", saved)
    assert preview.type == "notice"
    assert not (preview.tool_input or {}).get("form_replies_deferred")
    assert record_view(saved).tool_input == {"native_response_evidence": extension}


def test_minimal_acp_message_preview_preserves_patch_controls():
    from server.browser_messages import message_view
    from server.models import MessageContent, MessageRole

    metadata = {"request_id": "request", "attempt_id": "attempt",
                "record": {"version": 1, "source": {"kind": "acp", "session_id": "child", "root_session_id": "root"}}}
    controls = {"message_id": "child-message", "mode": "patch", "replace_content": True,
                "sender_session_id": "sender", "recipient_session_id": "child",
                "sender_message_id": None, "recipient_message_id": "previous"}
    message = MessageContent(role=MessageRole.system, type="text", seq=1, runtime_metadata=metadata,
        content="replacement " * 100, tool_input={"acp_session_message": {
            **controls, "blocks": [{"type": "resource", "resource": {"uri": "file:///summary", "text": "x" * 2048}}],
        }})
    shown = message_view("session", message, minimal=True)
    assert shown.type == "text" and shown.body_state == "preview"
    assert shown.detail_ref == "/api/sessions/session/messages/1"
    assert shown.runtime_metadata == message.runtime_metadata
    assert shown.tool_input == {"acp_session_message": controls}
    assert shown.content.startswith("replacement ") and shown.content.endswith("…")


@pytest.mark.parametrize(("mode", "control_padding", "unavailable"), [
    ("patch", 64_000, False),
    ("patch", 66_000, True),
    ("append", 0, True),
])
def test_acp_message_controls_take_precedence_over_optional_preview(mode, control_padding, unavailable):
    from server.browser_messages import MESSAGE_BYTES, event_view, message_view
    from server.models import MessageContent, MessageRole

    metadata = {"request_id": "request", "attempt_id": "attempt",
                "record": {"version": 1, "source": {"kind": "acp", "session_id": "root", "root_session_id": "root"}}}
    controls = {"message_id": "message", "mode": mode, "replace_content": True,
                "recipient_session_id": None, "extension": "x" * control_padding}
    body = "bounded preview " * 2_000
    inputs = {"acp_session_message": {**controls, "blocks": [{"type": "image", "data": "y" * 450}]}}
    message = MessageContent(role=MessageRole.system, type="text", seq=1, runtime_metadata=metadata,
                             content=body, tool_input=inputs)
    shown = message_view("session", message).model_dump()
    live = event_view({"type": "assistant_text", "seq": 1, "session_id": "session",
                       "content": body, "tool_input": inputs, "runtime_metadata": metadata})
    assert wire_size(shown) <= MESSAGE_BYTES
    assert shown["identity_unavailable"] == live["identity_unavailable"] == unavailable
    if unavailable:
        assert shown["type"] == "notice" and live["type"] == "browser_unavailable"
    else:
        assert shown["tool_input"] == live["tool_input"] == {"acp_session_message": controls}
        assert shown["content"] == live["content"] and shown["content"].endswith("…")


async def test_browser_socket_keeps_acp_replacement_and_appends_in_saved_order(export_runtime):
    db, manager, session, client, _, _ = export_runtime
    session.backend = "antigravity-cli"
    await db.update_session_field(session.id, backend=session.backend)
    metadata = {"request_id": "request", "attempt_id": "attempt", "record": {"version": 1,
        "source": {"kind": "acp", "session_id": "root", "root_session_id": "root"}}}
    # Each event fits the ACP producer budget even though the combined body exceeds a browser preview.
    chunks = ["old", "A" * 12_000, "B" * 12_000, "C" * 11_000]
    async with connection(manager, client.headers["Authorization"].removeprefix("Bearer ")) as browser:
        for seq, content in enumerate(chunks):
            mode = {"mode": "patch", "replace_content": True} if seq < 2 else {"mode": "append"}
            inputs = {"acp_session_message": {"message_id": "note", **mode}}
            await db.append_message(session.id, seq, "system", "text", content, runtime_metadata=metadata, tool_input=inputs)
            await manager._broadcast({"type": "assistant_text", "session_id": session.id, "seq": seq,
                                      "content": content, "tool_input": inputs, "runtime_metadata": metadata})
        live = [await frame(browser[1]) for _ in chunks]
    saved = (await client.get(f"/api/sessions/{session.id}?view=browser")).json()["messages"]
    assert [event["content"] for event in live] == chunks
    patches = [event["tool_input"]["acp_session_message"] for event in live]
    assert [(p["mode"], p.get("replace_content")) for p in patches] == [("patch", True)] * 2 + [("append", None)] * 2
    for seq, (event, row) in enumerate(zip(live, saved, strict=True)):
        assert event["type"] == "assistant_text" and event["session_id"] == session.id
        assert event["seq"] == row["seq"] == seq and event["body_state"] == "inline"
        for field in ("content", "tool_input", "runtime_metadata", "body_state", "detail_ref"):
            assert event[field] == row[field]


async def test_large_acp_message_keeps_patch_controls_in_browser_reads_and_typed_import(export_runtime):
    db, _, session, client, _, _ = export_runtime
    session.backend = "antigravity-cli"
    await db.update_session_field(session.id, backend=session.backend)
    metadata = {"request_id": "request", "attempt_id": "attempt", "record": {"version": 1,
        "source": {"kind": "acp", "session_id": "child", "root_session_id": "root"}, "work": {"card_id": "card"}}}
    controls = {"message_id": "child-message", "mode": "patch", "replace_content": True,
                "sender_session_id": "root", "recipient_session_id": "child",
                "sender_message_id": None, "recipient_message_id": "previous"}
    complete = {"acp_session_message": {**controls, "blocks": [
        {"type": "resource", "resource": {"uri": "file:///note", "text": "x" * 20_000}},
    ]}}
    await db.append_message(session.id, 0, "system", "native_subagent", None, runtime_metadata=metadata,
                            tool_input={"task_id": "child", "card_id": "card", "status": "unknown"})
    await db.append_message(session.id, 1, "system", "text", "Replacement", runtime_metadata=metadata,
                            tool_input=complete)
    base = f"/api/sessions/{session.id}"
    exported = await client.get(base + "/message-export")
    assert exported.status_code == 200, exported.text
    restored = await client.post("/api/sessions/import", json={"name": "Restored ACP patch",
        "backend": session.backend, "working_dir": session.working_dir, "agent_id": session.agent_id,
        "typed_transcript": True, "messages": exported.json()["messages"]})
    assert restored.status_code == 201, restored.text
    imported = f"/api/sessions/{restored.json()['id']}"
    for url in (f"{base}?view=browser", f"{base}/messages?before_seq=2&view=browser",
                f"{base}/native-details/0?view=browser", f"{imported}?view=browser"):
        response = await client.get(url)
        assert response.status_code == 200, response.text
        row, = [row for row in response.json()["messages"] if row["type"] == "text"]
        assert row["role"] == "system" and row["content"] == "Replacement"
        assert row["tool_input"] == {"acp_session_message": controls}
        assert row["body_state"] == "preview" and row["detail_ref"]
        assert row["runtime_metadata"]["record"]["source"]["session_id"] == "child"
        detail = await client.get(row["detail_ref"], params={"view": "browser"})
        assert detail.status_code == 200, detail.text
        assert detail.json()["tool_input"] == complete


@pytest.mark.parametrize("changed", [False, True])
def test_acp_read_patch_evidence_in_live_and_saved_previews(changed):
    from server.browser_messages import event_view, page_view
    from server.models import MessagePage, ToolPatchMessage

    source = {"kind": "acp", "session_id": "root", "root_session_id": "root"}
    identity = {"request_id": "r", "attempt_id": "a", "tool_call_id": "call", "record": {"version": 1, "source": source}}
    meta = {"version": 1, "kind": "read", "status": "completed"}
    block = {"type": "content", "content": {"type": "text", "text": "x" * 32000}}
    if changed:
        block = {"type": "diff", "path": "/" + "x" * 32000}
        meta["content"] = [block]
    patch = ToolPatchMessage(role="tool", type="tool_patch", seq=9, tool_use_id="read", tool_name="read_file",
        runtime_metadata=identity, content={"mode": "update", "content": [block]}, tool_input={"_acp": meta})
    saved = page_view("s", MessagePage(messages=[patch])).messages[0].model_dump()
    live = event_view({"type": "tool_patch", "session_id": "s", "seq": 9, "tool_use_id": "read", "tool": "read_file",
                       "runtime_metadata": identity, "content": patch.model_dump(exclude_unset=True)["content"],
                       "tool_input": patch.tool_input})
    for row in (live, saved):
        assert row["body_state"] == "preview" and row["tool_patch_omitted"] == ["content"]
        assert row["content"]["mode"] == "update" and "content" not in row["content"]
        assert (row["tool_input"] or {}).get("_acp") == (None if changed else meta)


def test_unnamed_acp_edits_for_browser_replay(request):
    from server.browser_messages import native_view, page_view, record_view
    from server.models import (
        MessagePage,
        NativeDetailPage,
        RuntimeToolResultMessage,
        RuntimeToolUseMessage,
        SubagentRun,
        ToolPatchMessage,
    )

    actual = {}
    for subject in ("root", "child"):
        source = {"kind": "acp", "session_id": subject, "root_session_id": "root"}
        record = {"version": 1, "source": source}
        if subject == "child":
            record["work"] = {"card_id": "helper"}
        identity = {"request_id": "r", "attempt_id": "a", "record": record}
        call = {"tool_name": "ACP tool", "tool_use_id": "edit", "runtime_metadata": {**identity, "tool_call_id": "call"}}
        edit = {"version": 1, "kind": "edit", "ambiguous_paths": False}
        change = {"type": "diff", "path": "/saved.ts", "oldText": "before", "newText": "after" + "x" * 32000}
        opening = RuntimeToolUseMessage(**call, role="assistant", type="tool_use", seq=1, tool_input={"_acp": edit})
        arguments = ToolPatchMessage(**call, role="tool", type="tool_patch", seq=2,
            content={"mode": "update", "raw_input": {"Replacement": "x" * 32000}})
        patch = ToolPatchMessage(**call, role="tool", type="tool_patch", seq=3, tool_input={"_acp": edit},
            content={"mode": "update", "content": [change]})
        result = RuntimeToolResultMessage(**call, role="tool", type="tool_result", seq=4, content="", is_error=False,
            tool_input={"acp_output": "content", "_acp": {**edit, "status": "completed"}})
        rows = [opening, arguments, patch, result]
        if subject == "root":
            page = page_view("s", MessagePage(messages=rows))
        else:
            child = SubagentRun(task_id="helper", card_id="helper", runtime_metadata=identity)
            page = native_view("s", NativeDetailPage(anchor_seq=0, availability="available", child=child, messages=rows))
        assert [row.tool_patch_omitted for row in page.messages] == [None, ["raw_input"], ["content"], None]
        full = record_view(patch).model_dump(mode="json", exclude_none=True)
        assert full["content"]["content"][0] == change
        # Drop only the padding after testing the actual preview budget and full record.
        full["content"]["content"][0]["newText"] = "after"
        actual[subject] = {"page": page.model_dump(mode="json", exclude_none=True), "full": full}
    samples = json.loads(CONTROL_SAMPLES.read_text())
    if request.config.getoption("--update-ws-fixtures"):
        samples["unnamed_acp_edit"] = actual
        CONTROL_SAMPLES.write_text(json.dumps(samples, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    assert samples["unnamed_acp_edit"] == actual


def test_equal_width_tool_previews_for_browser_replay(request):
    from server.browser_messages import page_view
    from server.models import (
        MessagePage,
        RuntimeToolResultMessage,
        RuntimeToolUseMessage,
    )

    session = "sample-session"
    key = ("request", "attempt", "call")
    metadata = {"request_id": key[0], "attempt_id": key[1], "tool_call_id": key[2],
        "record": {"version": 1, "source": {"kind": "acp", "session_id": "root", "root_session_id": "root"}}}
    alias = "provider-" + "x" * 28_000
    name, body = "n" * 507 + "\x1b", "c" * 507 + "\x1b"
    opening = RuntimeToolUseMessage.model_validate({"role": "assistant", "type": "tool_use", "seq": 1,
        "runtime_metadata": metadata, "tool_use_id": alias, "tool_name": name,
        "tool_input": {"file_path": "/known-path", "oversized": "x" * 20_000}})
    settlement = RuntimeToolResultMessage.model_validate({"role": "tool", "type": "tool_result", "seq": 3,
        "runtime_metadata": metadata, "tool_use_id": alias, "content": body,
        "tool_input": {"filler": "f" * 14_000, "oversized": "x" * 20_000}})
    # In the wider page the rows fit independently. In the narrower page the
    # settlement must share its byte budget with the opening's preview.
    wide = page_view(session, MessagePage(messages=[opening, settlement]), {key: [opening]})
    narrow = page_view(session, MessagePage(messages=[settlement], has_more_messages=True), {key: [opening]})
    context = narrow.messages[0].tool_context
    assert context and len(context) == 1
    assert all(row.body_state == "preview" for row in (*wide.messages, *narrow.messages, *context))
    assert wide.messages[0].tool_name == name
    assert wide.messages[1].content == body
    assert context[0].tool_name == name[:-1] + "…"
    assert narrow.messages[0].content == body[:-1] + "…"

    # Normalize the padding after projecting. The browser replays the
    # selected rows, preview flags and exact projected text.
    for row in (*wide.messages, *narrow.messages, *context):
        row.tool_use_id = "provider-tool"
    wide.messages[1].tool_input = {"filler": "payload"}
    actual = {label: page.model_dump(mode="json", exclude_none=True) for label, page in (("wide", wide), ("narrow", narrow))}
    samples = json.loads(CONTROL_SAMPLES.read_text())
    if request.config.getoption("--update-ws-fixtures"):
        samples["equal_width_tool_previews"] = actual
        CONTROL_SAMPLES.write_text(json.dumps(samples, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    assert samples["equal_width_tool_previews"] == actual


async def test_historical_ignored_baseline_stays_private_in_all_browser_message_reads(export_runtime):
    db, _, session, client, _, _ = export_runtime
    baseline = '{"version":1,"paths":["private-build-directory"]}'
    await db.append_message(session.id, 0, "user", "text", "Original input", git_ignored_baseline=baseline)
    assert (await db.load_messages(session.id))[0]["git_ignored_baseline"] == baseline
    base = f"/api/sessions/{session.id}"
    for endpoint in (base, base + "?view=browser", base + "/messages/0", base + "/messages/0?view=browser",
                     base + "/messages?before_seq=1&view=browser"):
        response = await client.get(endpoint)
        assert response.status_code == 200
        assert "git_ignored_baseline" not in response.text
        assert "private-build-directory" not in response.text


@pytest.mark.parametrize("is_error", [True, None, False])
async def test_saved_claude_diagnostic_survives_browser_projection(export_runtime, is_error):
    from server.browser_messages import event_view

    db, _, session, client, _, _ = export_runtime
    body = "Permission denied " * 512
    metadata = {"request_id": "r", "attempt_id": "a", "tool_call_id": "read",
                "record": {"version": 1, "source": {"kind": "claude", "session_id": session.claude_session_id}}}
    await db.append_message(session.id, 0, "assistant", "tool_use", "", tool_name="Read", tool_use_id="read",
                            tool_input={"file_path": "example"}, runtime_metadata=metadata)
    await db.append_message(session.id, 1, "tool", "tool_result", body, tool_name="Read", tool_use_id="read",
                            is_error=is_error, runtime_metadata=metadata)
    base = f"/api/sessions/{session.id}"
    current = (await client.get(base + "?view=browser")).json()["messages"][1]
    history = (await client.get(base + "/messages?before_seq=2&view=browser")).json()["messages"][1]
    saved = event_view({"type": "tool_result", "session_id": session.id, "seq": 1, "tool": "Read",
                        "tool_use_id": "read", "output": body, "is_error": is_error, "runtime_metadata": metadata})
    assert history == current
    assert saved["output"] == current["content"]
    if is_error is False:
        assert current["body_state"] == "preview" and wire_size(current["content"]) <= 8192
    else:
        assert current["body_state"] == "inline" and current["content"] == body


async def test_saved_tool_text_uses_a_short_browser_preview_and_an_exact_detail(export_runtime):
    from server.browser_messages import event_view

    db, _, session, client, _, _ = export_runtime
    body = '结果 "ok"\n' * 1400
    await db.append_message(session.id, 0, "tool", "tool_result", body, tool_use_id="read", is_error=False)
    await db.append_message(session.id, 1, "assistant", "text", body)
    base = f"/api/sessions/{session.id}"
    snapshot = (await client.get(base + "?view=browser")).json()
    history = (await client.get(base + "/messages?before_seq=2&view=browser")).json()
    result, reply = snapshot["messages"]
    assert history["messages"] == [result, reply]
    assert result["body_state"] == "preview" and result["detail_ref"] == base + "/messages/0"
    assert result["content"].endswith("…") and body.startswith(result["content"][:-1])
    assert wire_size(result["content"]) <= 8192
    assert reply["content"] == body and reply["body_state"] == "inline"
    live = {"type": "tool_result", "session_id": session.id, "tool_use_id": "read", "output": body, "is_error": False}
    assert event_view(live)["output"] == body
    saved = event_view({**live, "seq": 0})
    assert saved["output"] == result["content"] and saved["detail_ref"] == result["detail_ref"]
    assert saved["is_error"] is False and saved["tool_use_id"] == result["tool_use_id"] == "read"
    assert (await client.get(result["detail_ref"] + "?view=browser")).json()["content"] == body
    assert (await client.get(base)).json()["messages"][0]["content"] == body


@pytest.mark.parametrize("record", ["head_tail_inline", "head_tail_preview", "legacy_preview"])
async def test_saved_command_capture_is_independent_of_browser_preview_and_old_records(export_runtime, record):
    from server.harness.codex_items import item_events
    from server.models import RuntimeMetadata

    db, manager, session, client, _, _ = export_runtime
    notice = "[输出已缩短：仅保存收到输出的头尾，中间未归档；以下不是完整日志。]"
    native = {"id": "original", "type": "commandExecution", "command": "produce", "cwd": "/tmp",
        "commandActions": [], "status": "completed", "aggregatedOutput": "old or new output\n" * 20_000}
    if record == "legacy_preview":
        body, inputs = native["aggregatedOutput"], {"native_item": native}
    else:
        if record == "head_tail_preview":
            native["annotation"] = "Received extra metadata " * 10_000
        value = item_events("item/completed", {"item": native}).events[0]
        body, inputs = value.content, value.tool_input
    metadata = {"request_id": "request", "attempt_id": "attempt", "native": {
        "thread_id": "root", "turn_id": "turn", "root_thread_id": "root", "root_turn_id": "turn", "item_id": "original"}}
    metadata = RuntimeMetadata.model_validate(metadata).model_dump()
    await db.append_message(session.id, 0, "tool", "tool_result", body, tool_input=inputs,
        tool_use_id="original", runtime_metadata=metadata)
    shown = (await client.get(f"/api/sessions/{session.id}?view=browser")).json()["messages"][0]
    assert shown["body_state"] == ("inline" if record == "head_tail_inline" else "preview")
    if record != "legacy_preview":
        assert not shown["content"].startswith(notice)
        assert shown["content"].startswith("old or new output\n")
    async with connection(manager, client.headers["Authorization"].removeprefix("Bearer ")) as browser:
        await manager._broadcast({"type": "tool_result", "session_id": session.id, "seq": 0,
            "output": body, "tool_input": inputs, "tool_use_id": "original", "runtime_metadata": metadata})
        wire = await frame(browser[1])
    if record != "legacy_preview":
        assert not wire["output"].startswith(notice)
    detail = (await client.get(f"/api/sessions/{session.id}/messages/0?view=browser")).json()
    assert detail["content"] == (body.removeprefix(notice + "\n") if record != "legacy_preview" else body)
    assert detail["tool_input"] == inputs
    raw = (await client.get(f"/api/sessions/{session.id}/messages/0")).json()
    page = (await client.get(f"/api/sessions/{session.id}/message-export")).json()["messages"][0]
    typed_response = await client.get(f"/api/sessions/{session.id}/transcript-export")
    typed = json.loads(typed_response.text.strip())
    for key, expected in (("content", body), ("tool_input", inputs), ("runtime_metadata", metadata)):
        assert raw[key] == page[key] == expected
        assert json.loads(typed[key]) == expected
    assert ("output_capture" in raw["tool_input"]) == (record != "legacy_preview")
    assert (await db.load_messages(session.id))[0]["tool_input"] == inputs


@pytest.mark.parametrize("kind", ["command_inline", "command_preview", "command_unavailable"])
async def test_command_output_browser_projections_and_full_detail_replay(export_runtime, request, kind):
    from server.harness.codex_items import item_events

    db, manager, session, client, _, _ = export_runtime
    native = {"id": "command", "type": "commandExecution", "command": "produce", "status": "completed", "cwd": "/tmp", "commandActions": [],
        "aggregatedOutput": "HEAD\n" + "saved line\n" * 20_000 + "\nTAIL"}
    source = item_events("item/completed", {"item": native}).events[0]
    inputs = copy.deepcopy(source.tool_input)
    if kind == "command_preview":
        # A saved extension can push the whole capture out of the preview.
        inputs["output_capture"]["annotation"] = "saved extension " * 2_000
    root = "root" if kind != "command_unavailable" else "r" * (128 * 1024)
    identity = {"request_id": "request", "attempt_id": "attempt", "native": {
        "thread_id": "child", "turn_id": "child-turn", "root_thread_id": root, "root_turn_id": "root-turn"}}
    await db.append_message(session.id, 0, "system", "native_subagent", None, runtime_metadata=identity, created_at="2026-11-12T00:00:00Z",
        tool_input={"task_id": "child", "card_id": "card", "native_thread_id": "child", "native_turn_id": "child-turn", "status": "completed"})
    await db.append_message(session.id, 1, "tool", "tool_result", source.content, tool_input=inputs,
        tool_use_id="command", runtime_metadata=identity, created_at="2026-11-12T00:00:00Z")
    url = f"/api/sessions/{session.id}/messages/1"
    raw = (await client.get(url)).json()
    full = (await client.get(url + "?view=browser")).json()
    assert full == {**raw, "content": source.content.split("\n", 1)[1]}
    assert full["content"].startswith("HEAD\n") and full["content"].endswith("\nTAIL")
    assert "[... 中段已省略 ...]" in full["content"]
    snapshot = (await client.get(f"/api/sessions/{session.id}?view=browser")).json()
    history = (await client.get(f"/api/sessions/{session.id}/messages?before_seq=2&view=browser")).json()
    native_page = (await client.get(f"/api/sessions/{session.id}/native-details/0?view=browser")).json()
    shown = snapshot["messages"][-1]
    assert shown == history["messages"][-1] == native_page["messages"][-1]
    if kind == "command_inline":
        assert shown["body_state"] == "inline" and shown["content"] == full["content"]
    elif kind == "command_preview":
        assert shown["body_state"] == "preview" and "output_capture" not in shown["tool_input"]
        assert shown["content"] == full["content"]
    else:
        assert shown["identity_unavailable"]
    outgoing = {"type": "tool_result", "session_id": session.id, "seq": 1, "output": source.content,
        "tool_input": inputs, "tool_use_id": "command", "runtime_metadata": identity}
    original_event = copy.deepcopy(outgoing)
    async with connection(manager, client.headers["Authorization"].removeprefix("Bearer ")) as browser:
        await manager._broadcast(outgoing)
        event = await frame(browser[1])
    assert outgoing == original_event
    assert event["type"] == ("browser_unavailable" if kind == "command_unavailable" else "tool_result")
    if kind != "command_unavailable":
        assert event["output"] == shown["content"]
    assert (await client.get(url)).json() == raw
    assert (await client.get(f"/api/sessions/{session.id}/native-details/0")).json()["messages"][-1] == raw

    def stable(value):
        if isinstance(value, dict):
            return {key: stable(item) for key, item in value.items()}
        if isinstance(value, list):
            return [stable(item) for item in value]
        return value.replace(session.id, "sample-session").replace(root, "native-root") if isinstance(value, str) else value

    actual = stable({"message": shown, "event": event, "full": full, "native": native_page})
    samples = json.loads(CONTROL_SAMPLES.read_text())
    if request.config.getoption("--update-ws-fixtures"):
        samples[kind] = actual
        CONTROL_SAMPLES.write_text(json.dumps(samples, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    assert actual == samples[kind]


def test_large_file_change_opening_keeps_its_path_in_history_and_live_preview():
    from server.browser_messages import event_view, message_view
    from server.harness.codex_items import item_events
    from server.models import MessageContent

    patch = json.loads((Path(__file__).parent / "fixtures" / "codex-file-change-result.json").read_text())
    item = patch["item"]
    item["status"] = "inProgress"
    change = item["changes"][0]
    change["diff"] = "+" * (18 * 1024)
    opening = item_events("item/started", patch).events[0]
    metadata = {"request_id": "request", "attempt_id": "attempt", "tool_call_id": "change", "native": {
        "thread_id": patch["threadId"], "turn_id": patch["turnId"],
        "root_thread_id": patch["threadId"], "root_turn_id": patch["turnId"], "item_id": item["id"],
    }}
    saved = MessageContent.model_validate(dict(role="assistant", type="tool_use", seq=1, tool_name=opening.tool_name,
        tool_input=opening.tool_input, runtime_metadata=metadata))
    shown = message_view("s", saved)
    event = event_view({"type": "tool_use", "session_id": "s", "seq": 1, "tool": opening.tool_name,
        "input": opening.tool_input, "runtime_metadata": metadata})
    assert event["input"] == shown.tool_input
    assert shown.tool_input["item"]["changes"] == [{"path": change["path"]}]
    assert shown.detail_ref == event["detail_ref"] == "/api/sessions/s/messages/1"
    assert saved.tool_input["item"]["changes"][0]["diff"] == change["diff"]


@pytest.mark.parametrize("oversized", ["diff", "item-id"])
async def test_file_change_keeps_its_native_type_when_only_the_duplicate_item_exceeds_preview_budget(export_runtime, oversized):
    from server.harness.codex_items import item_events

    db, manager, session, client, _, _ = export_runtime
    patch = json.loads((Path(__file__).parent / "fixtures" / "codex-file-change-result.json").read_text())
    item = patch["item"]
    if oversized == "diff":
        item["changes"][0]["diff"] = "+" * (18 * 1024)
    else:
        item["id"] = "patch-" + "x" * (16 * 1024)
    result = item_events("item/completed", patch).events[0]
    metadata = {"request_id": "request", "attempt_id": "attempt", "native": {
        "thread_id": patch["threadId"], "turn_id": patch["turnId"],
        "root_thread_id": patch["threadId"], "root_turn_id": patch["turnId"], "item_id": item["id"],
    }}
    await db.append_message(session.id, 0, "tool", "tool_result", result.content, tool_name=result.tool_name,
        tool_input=result.tool_input, tool_use_id=result.tool_use_id, runtime_metadata=metadata)
    async with connection(manager, client.headers["Authorization"].removeprefix("Bearer ")) as browser:
        await manager._broadcast({"type": "tool_result", "session_id": session.id, "seq": 0,
            "output": result.content, "tool_input": result.tool_input, "tool_use_id": result.tool_use_id,
            "runtime_metadata": metadata})
        event = await frame(browser[1])
    snapshot = (await client.get(f"/api/sessions/{session.id}?view=browser")).json()["messages"][0]
    assert event["output"] == snapshot["content"] == result.content
    assert "tool" not in event and snapshot["tool_name"] == "fileChange"
    assert event["runtime_metadata"] == snapshot["runtime_metadata"]
    assert event["runtime_metadata"]["native"]["item_id"] == item["id"]
    assert event["native_item_type"] == snapshot["native_item_type"] == "fileChange"
    assert "native_item" not in event["tool_input"] and "native_item" not in snapshot["tool_input"]
    full = (await client.get(f"/api/sessions/{session.id}/messages/0?view=browser")).json()
    assert full["tool_input"] == {"native_item": item}
    assert "native_item_type" not in full


@pytest.mark.parametrize("case", ["second_prefix", "inline", "no_capture", "mcp", "user", "assistant", "embedded", "other_notice", "no_newline"])
async def test_browser_output_filter_preserves_unproven_text(export_runtime, case):
    db, manager, session, client, _, _ = export_runtime
    notice = "[输出已缩短：仅保存收到输出的头尾，中间未归档；以下不是完整日志。]\n"
    body = notice + "BODY"
    inputs = {"output_capture": {"state": "head_tail"}}
    role, kind = "tool", "tool_result"
    if case == "second_prefix":
        body = notice + notice + "BODY"
    elif case == "inline":
        inputs["output_capture"]["state"] = "inline"
    elif case in {"no_capture", "mcp"}:
        inputs = {}
    elif case in {"user", "assistant"}:
        role, kind = case, "text"
    elif case == "embedded":
        body = "real output\n" + body
    elif case == "other_notice":
        body = "[Email content truncated for display.]\nBODY"
    elif case == "no_newline":
        body = notice.rstrip("\n")
    expected = notice + "BODY" if case == "second_prefix" else body
    tool = "mcp__custom__lookup" if case == "mcp" else None
    await db.append_message(session.id, 0, role, kind, body, tool_input=inputs, tool_name=tool)
    base = f"/api/sessions/{session.id}"
    assert (await client.get(base + "?view=browser")).json()["messages"][0]["content"] == expected
    assert (await client.get(base + "/messages/0?view=browser")).json()["content"] == expected
    async with connection(manager, client.headers["Authorization"].removeprefix("Bearer ")) as browser:
        field = "output" if kind == "tool_result" else "content"
        event = {"type": kind if kind == "tool_result" else "user_message" if role == "user" else "assistant_text",
            "session_id": session.id, "seq": 0, field: body, "tool_input": inputs, "tool": tool}
        await manager._broadcast(event)
        assert (await frame(browser[1]))[field] == expected
        assert event[field] == body
    assert (await client.get(base + "/messages/0")).json()["content"] == body


@pytest.mark.parametrize("kind", ["recovery", "async_question", "missing_final", "unavailable_question", "unavailable_small_question"])
async def test_minimal_public_projection_preserves_controls_for_browser_replay(export_runtime, request, kind):
    db, manager, session, client, _, _ = export_runtime
    prefix, source, native_root = control_sample(kind)
    unavailable = kind.startswith("unavailable_")
    if kind == "unavailable_small_question":
        assert wire_size(source.tool_input["questions"]) < 24 * 1024
        assert wire_size(source.tool_input["native_question"]) > 256 * 1024
    saved = []
    for message in [*prefix, source]:
        await db.append_message(session.id, message.seq, message.role.value, message.type, message.content,
            tool_input=message.tool_input, tool_use_id=message.tool_use_id, runtime_metadata=message.runtime_metadata.model_dump(mode="json"),
            created_at="2026-11-10T00:00:00Z")
        saved.append((await client.get(f"/api/sessions/{session.id}/messages/{message.seq}")).json())
    shown = (await client.get(f"/api/sessions/{session.id}?view=browser")).json()["messages"][-1]
    assert wire_size(shown) <= 64 * 1024
    assert shown["identity_unavailable"] == unavailable
    assert shown["body_state"] == "preview" and shown["detail_ref"]
    assert saved[-1]["content"] == source.content and saved[-1]["tool_input"] == source.tool_input
    async with connection(manager, client.headers["Authorization"].removeprefix("Bearer ")) as browser:
        outgoing = {"type": "assistant_text" if source.type == "text" else source.type,
            "session_id": session.id, "seq": source.seq, "content": source.content, "tool_input": source.tool_input,
            "runtime_metadata": source.runtime_metadata.model_dump(mode="json")}
        if source.type == "question_request":
            outgoing.pop("content")
            outgoing.pop("tool_input")
            outgoing.update(question_id=source.tool_use_id, questions=source.tool_input["questions"],
                request_id="request", attempt_id="attempt", deadline=None)
            if "native_question" in source.tool_input:
                outgoing["native_question"] = source.tool_input["native_question"]
        await manager._broadcast(outgoing)
        event = await frame(browser[1])
        if kind == "unavailable_small_question":
            await manager._broadcast({**outgoing, "seq": None})
            unsaved = await frame(browser[1])
            assert unsaved["type"] == "browser_unavailable" and unsaved["identity_unavailable"]
            assert unsaved["seq"] is None and unsaved["detail_ref"] is None
            assert wire_size(unsaved) <= 256 * 1024
    assert wire_size(event) <= 256 * 1024
    assert event["type"] == ("browser_unavailable" if unavailable else "assistant_text" if source.type == "text" else source.type)
    if unavailable:
        assert event["identity_unavailable"] is True
        assert event["seq"] == source.seq
        assert event["detail_ref"] == f"/api/sessions/{session.id}/messages/{source.seq}"
        assert (await client.get(event["detail_ref"])).json() == saved[-1]

    # Normalize only identities after measuring the real wire representation.
    # Every occurrence maps identically, so matching and distinctness survive.
    def stable(value):
        if isinstance(value, dict):
            return {key: stable(item) for key, item in value.items()}
        if isinstance(value, list):
            return [stable(item) for item in value]
        if isinstance(value, str):
            return value.replace(native_root, "native-root").replace(session.id, "sample-session")
        return value

    actual = stable({"message": shown, "event": event, "prefix": saved[:-1]})
    if unavailable:
        actual["full"] = stable(saved[-1])
    samples = json.loads(CONTROL_SAMPLES.read_text())
    if request.config.getoption("--update-ws-fixtures"):
        samples[kind] = actual
        CONTROL_SAMPLES.write_text(json.dumps(samples, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    assert actual == samples[kind]
    if kind == "recovery":
        assert event["content"]["code"] == "transient_error" and event["content"]["attempt"] == 1
        assert shown["content"]["maximum"] == 2 and shown["content"]["delay"] == 0.5
    elif kind == "async_question":
        assert shown["tool_input"]["async_questions_preview"] and event["tool_input"]["async_questions_preview"]
    elif kind == "missing_final":
        assert shown["content"]["recording_issues"] == {"native_final_missing": 1}
        assert event["content"]["recording_issues"] == {"native_final_missing": 1}
        assert event["content"]["final_answer"] == source.content["final_answer"]


async def test_saved_card_externalizes_display_text_before_original_identity(export_runtime):
    db, _, session, client, _, _ = export_runtime
    details = {"card_id": "original-card", "task_id": "original-task", "native_thread_id": "original-child",
        "native_turn_id": "original-turn", "status": "failed", "name": "Name " * 20_000,
        "agent_path": "/child" * 20_000, "description": "Description " * 20_000,
        "steps": [f"step-{index} " * 1_000 for index in range(20)]}
    await db.append_message(session.id, 0, "system", "native_subagent", None, tool_input=details)
    shown = (await client.get(f"/api/sessions/{session.id}?view=browser")).json()["messages"][0]
    assert wire_size(shown) <= 64 * 1024 and not shown["identity_unavailable"]
    for key in ("card_id", "task_id", "native_thread_id", "native_turn_id", "status"):
        assert shown["tool_input"][key] == details[key]
    assert shown["tool_input"]["display_truncated"]
    assert wire_size(shown["tool_input"]["name"]) <= 4 * 1024
    assert wire_size(shown["tool_input"]["agent_path"]) <= 4 * 1024
    assert wire_size(shown["tool_input"]["description"]) <= 4 * 1024
    assert len(shown["tool_input"]["steps"]) == 12
    assert shown["tool_input"]["steps"][-1].startswith("step-19 ")
    assert (await client.get(shown["detail_ref"])).json()["tool_input"] == details


@pytest.mark.parametrize(("spare_bytes", "shows_provenance"), [
    (len(b',"acp_subagent_invocation":true') - 1, False),
    (len(b',"acp_subagent_invocation":true'), True),
])
def test_acp_invocation_provenance_uses_the_message_budget(spare_bytes, shows_provenance):
    from server.browser_messages import MESSAGE_BYTES, page_view
    from server.models import LegacyMessageContent, MessagePage

    inputs = {"card_id": "call", "task_id": "call", "tool_call_id": "call", "status": "unknown",
              "description": "d" * 6_000, "padding": ""}
    card = LegacyMessageContent(role="system", type="native_subagent", seq=9, tool_input=inputs)
    baseline, = page_view("session", MessagePage(messages=[card])).messages
    inputs["padding"] = "p" * (MESSAGE_BYTES - wire_size(baseline.model_dump(mode="json")) - spare_bytes)
    card = card.model_copy(update={"tool_input": inputs})
    page = MessagePage(messages=[card])
    baseline, = page_view("session", page).messages
    shown, = page_view("session", page, acp_invocations={9}).messages
    assert wire_size(baseline.model_dump(mode="json")) == MESSAGE_BYTES - spare_bytes
    assert wire_size(shown.model_dump(mode="json")) <= MESSAGE_BYTES
    assert (shown.acp_subagent_invocation is True) is shows_provenance
    assert (shown.seq, shown.detail_ref) == (9, "/api/sessions/session/messages/9")
    assert shown.tool_input == baseline.tool_input


def wire_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


@pytest.mark.parametrize("tool,arguments", [("Bash", {"command": "echo original"}),
    ("mcp__custom__lookup", {"id": "business-id", "input": None, "options": {"mode": "original"}})])
async def test_browser_tool_arguments_omit_proven_audit_copies_on_http_and_ws(export_runtime, tool, arguments):
    db, manager, session, client, _, _ = export_runtime
    metadata = {"request_id": "request", "attempt_id": "attempt", "native": {
        "thread_id": "root", "turn_id": "turn", "root_thread_id": "root", "root_turn_id": "turn", "item_id": "native-tool"}}
    inputs = {**arguments, "native_item": {"id": "native-tool", "type": "mcpToolCall", "arguments": arguments,
        "audit_extension": "audit copy " * 5_000}}
    await db.append_message(session.id, 0, "assistant", "tool_use", None, tool_name=tool, tool_use_id="tool-id",
        tool_input=inputs, runtime_metadata=metadata)
    url = f"/api/sessions/{session.id}/messages/0"
    raw = (await client.get(url)).json()
    shown = (await client.get(f"/api/sessions/{session.id}?view=browser")).json()["messages"][0]
    assert shown["tool_input"] == arguments
    assert shown["body_state"] == "inline" and shown["detail_ref"] is None
    detail = (await client.get(url + "?view=browser")).json()
    assert detail["tool_input"] == arguments
    assert detail["runtime_metadata"] == raw["runtime_metadata"]
    assert wire_size(detail) < wire_size(raw) / 10
    async with connection(manager, client.headers["Authorization"].removeprefix("Bearer ")) as browser:
        outgoing = {"type": "tool_use", "session_id": session.id, "seq": 0, "tool": tool, "tool_use_id": "tool-id",
            "input": inputs, "runtime_metadata": metadata}
        await manager._broadcast(outgoing)
        event = await frame(browser[1])
    assert event["input"] == arguments and event["body_state"] == "inline"
    assert wire_size(event) < wire_size(outgoing) / 10
    assert outgoing["input"] == inputs
    assert (await client.get(url)).json() == raw


@pytest.mark.parametrize("provenance", ["missing", "different", "native_only", "large_arguments"])
async def test_browser_full_tool_detail_preserves_business_payload_and_unproven_inputs(export_runtime, provenance):
    db, _, session, client, _, _ = export_runtime
    parameters = {"id": "business-id", "input": None, "request_context": {"caller": "business caller"},
        "payload": "original " * 10_000}
    inputs = {**parameters, "native_item": {"type": "unknown-tool", "id": "original-item", "unknown_value": "original observation"}}
    metadata = {"request_id": "r", "attempt_id": "a", "native": {
        "thread_id": "root", "turn_id": "turn", "root_thread_id": "root", "root_turn_id": "turn",
        "item_id": "different-item" if provenance == "different" else "original-item"}}
    if provenance == "native_only":
        inputs = {"native_item": inputs["native_item"]}
    await db.append_message(session.id, 0, "assistant", "tool_use", None, tool_name="custom", tool_input=inputs,
        runtime_metadata=None if provenance == "missing" else metadata)
    url = f"/api/sessions/{session.id}/messages/0"
    original = (await client.get(url)).json()
    shown = (await client.get(url + "?view=browser")).json()
    expected = parameters if provenance == "large_arguments" else inputs
    assert shown == {**original, "tool_input": expected}
    if provenance == "large_arguments":
        preview = (await client.get(f"/api/sessions/{session.id}?view=browser")).json()["messages"][0]
        assert preview["body_state"] == "preview" and preview["detail_ref"] == url
    assert (await client.get(url)).json() == original


async def test_browser_page_rebudgets_an_evicted_opener_at_the_exact_wire_limit(export_runtime, monkeypatch):
    from server import browser_messages

    db, _, session, client, _, _ = export_runtime
    await db.update_session_field(session.id, backend="antigravity-cli")
    source = {"kind": "acp", "session_id": "root", "root_session_id": "root"}
    calls = [{"request_id": "request", "attempt_id": "attempt", "tool_call_id": name,
              "record": {"version": 1, "source": source}} for name in ("first", "second")]
    inputs = [{"nested": [{"name": '中文"\\\n' * 300, "value": None}]}, {"nested": [{}]}]
    for seq, call in enumerate(calls):
        await db.append_message(session.id, seq, "assistant", "tool_use", None, tool_name="read",
                                tool_input=inputs[seq], runtime_metadata=call)
    await db.append_message(session.id, 2, "assistant", "text", "legacy" * 100)
    for seq, call in enumerate(calls, 3):
        await db.append_message(session.id, seq, "tool", "tool_result", {"values": [1e-5, None]}, runtime_metadata=call)

    async def read(before, limit):
        response = await client.get(f"/api/sessions/{session.id}/messages", params={
            "view": "browser", "before_seq": before, "limit": limit,
        })
        assert response.status_code == 200, response.text
        return response.json(), len(message_array_bytes(response.content))

    # Four bare rows fit. Adding the first opener as context displaces
    # the second opener, which now needs to be included as context too.
    expected, budget = await read(5, 2)
    assert [row["seq"] for row in expected["messages"]] == [3, 4]
    for seq, message in enumerate(expected["messages"]):
        opening, = message["tool_context"]
        assert (opening["seq"], opening["tool_input"]) == (seq, inputs[seq])
    monkeypatch.setattr(browser_messages, "COLLECTION_BYTES", budget)
    assert await read(5, 4) == (expected, budget)
    older, size = await read(expected["oldest_loaded_seq"], 4)
    assert size <= budget and not older["has_more_messages"]
    assert [row["seq"] for row in older["messages"]] == [0, 1, 2]
    monkeypatch.setattr(browser_messages, "COLLECTION_BYTES", budget - 1)
    smaller, size = await read(5, 4)
    assert size < budget and smaller["oldest_loaded_seq"] == 4
    assert smaller["messages"] == expected["messages"][1:]


@pytest.mark.parametrize("archived", [False, True], ids=["active", "archived"])
async def test_browser_windows_are_byte_bounded_and_page_without_holes(export_runtime, archived):
    db, manager, session, client, _, _ = export_runtime
    body = '中\\"\n' * 6_000
    for seq in range(100):
        await db.append_message(session.id, seq, "assistant", "text", body)
    if archived:
        await manager.archive_session(session.id, replace=False)
    base = f"/api/sessions/{session.id}"
    full = (await client.get(base)).json()
    assert full["archived"] is archived
    assert [row["seq"] for row in full["messages"]] == list(range(100))
    assert all(row["content"] == body for row in full["messages"])
    page = (await client.get(base, params={"view": "browser"})).json()
    assert page["archived"] is archived
    assert wire_size(page["messages"]) <= 2 * 1024 * 1024
    assert 0 < page["oldest_loaded_seq"] == page["messages"][0]["seq"] < 99
    assert page["next_message_seq"] == 100
    collected = page["messages"]
    while page["has_more_messages"]:
        cursor = page["oldest_loaded_seq"]
        response = await client.get(f"/api/sessions/{session.id}/messages", params={"view": "browser", "before_seq": cursor})
        assert response.status_code == 200
        page = response.json()
        assert wire_size(page["messages"]) <= 2 * 1024 * 1024
        assert page["oldest_loaded_seq"] == page["messages"][0]["seq"] < cursor
        collected = page["messages"] + collected
    assert [row["seq"] for row in collected] == list(range(100))
    assert all(row["body_state"] == "preview" and wire_size(row) <= 64 * 1024 for row in collected)


@pytest.mark.parametrize("archived", [False, True])
async def test_full_detail_rechecks_account_session_missing_and_duplicate_sequence(export_runtime, archived):
    db, manager, session, client, _, _ = export_runtime
    await db.append_message(session.id, 0, "assistant", "text", "full original")
    if archived:
        await manager.archive_session(session.id, replace=False)
    url = f"/api/sessions/{session.id}/messages/0"
    assert (await client.get(url)).json()["content"] == "full original"
    _, foreign = await create_account(db, username="foreign-details")
    assert (await client.get(url, headers={"Authorization": f"Bearer {foreign}"})).status_code == 404
    assert (await client.get(url, headers={"Authorization": ""})).status_code == 401
    assert (await client.get(url.replace("/0", "/1"))).status_code == 404
    async with db.transaction() as tx:
        await tx.execute("DROP INDEX messages_unique_sequence")
        await tx.execute("INSERT INTO messages(session_id,seq,role,type,content) VALUES(?,0,'assistant','text','\"duplicate\"')", (session.id,))
    assert (await client.get(url)).status_code == 409
    async with db.transaction() as tx:
        await tx.execute("DELETE FROM messages WHERE session_id=?", (session.id,))
    assert (await client.get(url)).status_code == 404


@pytest.mark.parametrize("kind", ["text", "tool_use", "tool_result", "result"])
async def test_preview_has_one_body_source_and_full_detail_preserves_large_structures(export_runtime, kind):
    db, _, session, client, _, _ = export_runtime
    large = "原文\\\"\n" * 110_000
    body = {"kind": "outcome", "operation": "message", "request_id": "request-original", "status": "failed",
            "message": large, "recovery": {}, "recording_integrity": "complete"} if kind == "result" else large
    arguments = {"payload": {"large": large}} if kind == "tool_use" else {
        "native_item": {"type": "agentMessage", "text": large},
        "request_context": {"source": "human", "request_id": "request-original", "content": large}}
    await db.append_message(session.id, 0, "assistant", kind, body, tool_input=arguments)
    raw = (await client.get(f"/api/sessions/{session.id}/messages/0")).json()
    assert raw["content"] == body and raw["tool_input"] == arguments
    shown = (await client.get(f"/api/sessions/{session.id}?view=browser")).json()["messages"][0]
    assert shown["body_state"] == "preview" and wire_size(shown) <= 64 * 1024
    assert shown["detail_ref"] == f"/api/sessions/{session.id}/messages/0"
    if kind == "result":
        assert shown["content"]["status"] == "failed" and shown["content"]["request_id"] == "request-original"
    if kind == "text":
        assert shown["tool_input"]["request_context"]["source"] == "human"
        assert "content" not in shown["tool_input"]["request_context"]
        assert "text" not in shown["tool_input"]["native_item"]


async def test_oversized_original_identity_is_explicitly_unavailable_in_browser_only(export_runtime):
    db, _, session, client, _, _ = export_runtime
    identity = {"request_id": "r", "attempt_id": "a", "native": {
        "thread_id": "native" * 20_000, "turn_id": "turn", "root_thread_id": "root", "root_turn_id": "turn"}}
    await db.append_message(session.id, 0, "assistant", "text", "Original saved body", runtime_metadata=identity)
    display = (await client.get(f"/api/sessions/{session.id}?view=browser")).json()["messages"][0]
    assert display["identity_unavailable"] and display["body_state"] == "preview"
    assert wire_size(display) <= 64 * 1024 and display["runtime_metadata"] is None
    original = (await client.get(display["detail_ref"])).json()
    assert original["runtime_metadata"]["native"]["thread_id"] == identity["native"]["thread_id"]
    assert original["runtime_metadata"]["request_id"] == "r"


async def test_large_asynchronous_question_keeps_its_cue_and_original_full_body(export_runtime):
    db, _, session, client, _, _ = export_runtime
    item = {"type": "agentMessage", "questions": [{"title": "Original question " * 40_000}], "text": "Original body"}
    await db.append_message(session.id, 0, "assistant", "text", "Original body", tool_input={"native_item": item})
    shown = (await client.get(f"/api/sessions/{session.id}?view=browser")).json()["messages"][0]
    assert shown["body_state"] == "preview" and wire_size(shown) <= 64 * 1024
    assert shown["tool_input"]["async_questions_preview"] is True
    full = (await client.get(shown["detail_ref"])).json()
    assert full["tool_input"] == {"native_item": item}


@pytest.mark.parametrize("retire", ["delete", "revoke"])
async def test_full_reference_loses_access_after_public_deletion_or_logout(export_runtime, retire):
    db, _, session, client, _, _ = export_runtime
    await db.append_message(session.id, 0, "assistant", "text", "Saved original")
    ref = f"/api/sessions/{session.id}/messages/0"
    assert (await client.get(ref)).status_code == 200
    if retire == "delete":
        assert (await client.delete(f"/api/sessions/{session.id}")).status_code == 204
        expected = 404
    else:
        assert (await client.post("/api/auth/logout")).status_code == 204
        expected = 401
    assert (await client.get(ref)).status_code == expected


@pytest.mark.parametrize("reference_bytes", [30 * 1024, 90 * 1024])
async def test_terminal_reference_precedes_diagnostic_budget_in_http_and_ws(export_runtime, reference_bytes):
    db, manager, session, client, _, _ = export_runtime
    final = {"thread_id": "f" * reference_bytes, "turn_id": "final-turn", "message_seqs": [0]}
    metadata = {"request_id": "r", "attempt_id": "a", "native": {
        "thread_id": "n" * (20 * 1024), "turn_id": "t", "root_thread_id": "root", "root_turn_id": "t"}}
    body = {"kind": "outcome", "operation": "message", "request_id": "r", "status": "success",
        "final_answer": final, "message": "diagnostic" * 100_000, "recovery": {}}
    inputs = {"attempt_context": {"request_id": "r", "attempt_id": "a"},
        "rejected_input": {"content": "d" * (12 * 1024), "attachment_ids": []}}
    await db.append_message(session.id, 0, "system", "result", body, tool_input=inputs, runtime_metadata=metadata)
    saved = (await client.get(f"/api/sessions/{session.id}/messages/0")).json()
    assert saved["content"] == body and saved["runtime_metadata"]["native"]["thread_id"] == metadata["native"]["thread_id"]
    shown = (await client.get(f"/api/sessions/{session.id}?view=browser")).json()["messages"][0]
    assert wire_size(shown) <= 64 * 1024
    if reference_bytes == 30 * 1024:
        assert not shown["identity_unavailable"]
        assert shown["content"]["final_answer"] == final and shown["runtime_metadata"] == saved["runtime_metadata"]
        assert shown["tool_input"]["attempt_context"] == inputs["attempt_context"]
    else:
        assert shown["identity_unavailable"] and "success" in shown["content"]
    assert (await client.get(shown["detail_ref"])).json()["content"] == body
    async with connection(manager, client.headers["Authorization"].removeprefix("Bearer ")) as browser:
        await manager._broadcast({"type": "result", "session_id": session.id, "seq": 0, "terminal": True,
            "content": body, "tool_input": inputs, "runtime_metadata": metadata})
        received = await frame(browser[1])
        assert wire_size(received) <= 256 * 1024
        if reference_bytes == 30 * 1024:
            assert received["type"] == "result" and received["content"]["final_answer"] == final
            assert received["runtime_metadata"] == saved["runtime_metadata"]
        else:
            assert received["type"] == "browser_unavailable" and "success" in received["message"]


async def test_large_rejected_draft_has_bounded_recovery_cue_in_http_and_ws(export_runtime):
    db, manager, session, client, _, _ = export_runtime
    body = {"kind": "outcome", "operation": "message", "request_id": "r", "status": "failed",
            "code": "turn_timeout", "message": "Turn timed out during preparation", "recovery": {}}
    inputs = {"rejected_input": {"content": "Entire original draft " * 2000, "attachment_ids": ["original-file"]}}
    await db.append_message(session.id, 0, "system", "result", body, tool_input=inputs)
    shown, = (await client.get(f"/api/sessions/{session.id}?view=browser")).json()["messages"]
    async with connection(manager, client.headers["Authorization"].removeprefix("Bearer ")) as browser:
        await manager._broadcast({"type": "result", "session_id": session.id, "seq": 0, "terminal": True,
                                  "content": body, "tool_input": inputs})
        wire = await frame(browser[1])
    for preview in (shown, wire):
        assert preview["body_state"] == "preview" and preview["content"]["request_id"] == "r"
        assert preview["tool_input"].get("rejected_input_preview") is True
        assert "rejected_input" not in preview["tool_input"] and wire_size(preview) < 4096
        full = (await client.get(preview["detail_ref"])).json()
        assert full["tool_input"] == inputs


async def test_pending_question_keeps_saved_reference_outside_the_browser_window(export_runtime, monkeypatch):
    from server.harness import HarnessEvent
    from server.runtime_records import ClaudeRecordSource

    _, manager, session, client, _, _ = export_runtime
    started, release, emitted, finish = (asyncio.Event() for _ in range(4))

    class Run(FakeRunBase):
        async def _start(self, *args, **kwargs):
            started.set()

        async def _stream(self):
            await release.wait()
            for index in range(100):
                yield HarnessEvent(type="text", content="Later text " * 4_000,
                                   answer_source=ClaudeRecordSource(
                                       kind="claude", session_id=session.claude_session_id, message_id=f"later-{index}",
                                   ))
            emitted.set()
            await finish.wait()
            yield HarnessEvent(type="result", session_id="question-browser-native")

        async def _stop_process(self):
            release.set()
            finish.set()

        async def interrupt(self):
            await self.stop()

    monkeypatch.setattr(manager, "_make_run", model_run_factory(lambda *args, **kwargs: Run()))
    questions = [{"question": "Question body " * 20_000, "options": [{"label": "Keep the exact original option"}]}]
    receipt = await manager.start_message(session.id, "Keep the question visible")
    try:
        await asyncio.wait_for(started.wait(), 2)
        question_id = await manager.create_pending_question(session.id, questions)
        release.set()
        await asyncio.wait_for(emitted.wait(), 4)
        response = (await client.get(f"/api/sessions/{session.id}?view=browser")).json()
        pending = next(row for row in response["pending_questions"] if row["question_id"] == question_id)
        assert pending["body_state"] == "preview" and pending["questions"] == []
        assert pending["message_seq"] < response["oldest_loaded_seq"]
        assert pending["detail_ref"] == f"/api/sessions/{session.id}/messages/{pending['message_seq']}"
        full = (await client.get(pending["detail_ref"])).json()
        assert full["tool_input"]["questions"] == questions
        assert manager.has_pending_question(session.id, question_id)
        assert (await client.get(f"/api/sessions/{session.id}")).json()["pending_questions"][0]["questions"] == questions
    finally:
        finish.set()
        release.set()
        await asyncio.wait_for(receipt.wait(), 5)


@pytest.mark.parametrize("sample", ["at-byte-limit", "over-byte-limit", "long-steps"])
async def test_browser_details_serialize_each_native_card_once(export_runtime, monkeypatch, sample):
    from pydantic import BaseModel

    from server.harness import SubagentUpdate
    from server.models import NativeDetailPage, SessionDetail, SubagentRun

    db, manager, session, client, _, _ = export_runtime
    identity = {"request_id": "request", "attempt_id": "attempt", "native": {
        "thread_id": "child", "turn_id": "child-turn", "root_thread_id": "root", "root_turn_id": "root-turn",
    }}
    association = {
        "task_id": "native-task", "card_id": "original-card", "tool_use_id": "native-use",
        "tool_call_id": "spawn-call", "native_thread_id": "child", "native_turn_id": "child-turn",
        "parent_thread_id": "root", "status": "completed",
    }
    summary = "中" * 1364 + ("!!!" if sample == "over-byte-limit" else "!!")
    steps = [f"step {seq}" for seq in range(12)] + ["🪶" * 260] if sample == "long-steps" else ["done"]
    fields = {**association, "summary": summary, "steps": steps}
    manager._record_subagent(session, SubagentUpdate(**fields, runtime_metadata=identity))
    await db.append_message(session.id, 0, "system", "native_subagent", None, tool_input=fields,
                            runtime_metadata=identity)
    await db.append_message(session.id, 1, "assistant", "text", "child output", runtime_metadata=identity)

    model_dump = BaseModel.model_dump
    card_dumps = []
    nested_dumps = []
    projected_fields = {SessionDetail: {"messages", "pending_questions", "subagents"},
                        NativeDetailPage: {"messages", "child"}}

    def observe_dump(model, *args, **kwargs):
        dumped = model_dump(model, *args, **kwargs)
        if type(model) is SubagentRun:
            card_dumps.append((model.task_id, kwargs.get("mode")))
        if type(model) in projected_fields:
            nested_dumps.append(set(dumped) & projected_fields[type(model)])
        return dumped

    monkeypatch.setattr(BaseModel, "model_dump", observe_dump)
    base = f"/api/sessions/{session.id}"
    native_url = f"{base}/native-details/0"
    shown_summary = "中" * 1363 + "…" if sample == "over-byte-limit" else summary
    shown_steps = steps[1:12] + ["🪶" * 254 + "…"] if sample == "long-steps" else steps
    serialization = {}
    for url, key in ((base, "subagents"), (native_url, "child")):
        card_dumps.clear()
        nested_dumps.clear()
        response = await client.get(url, params={"view": "browser"})
        serialization[key] = (card_dumps.copy(), nested_dumps.copy())
        assert response.status_code == 200, response.text
        shown = response.json()[key]
        original = await client.get(url)
        assert original.status_code == 200, original.text
        raw = original.json()[key]
        if key == "subagents":
            shown, = shown
            raw, = raw
        assert {field: shown[field] for field in association} == association
        native = shown["runtime_metadata"]["native"]
        assert {field: native[field] for field in identity["native"]} == identity["native"]
        assert raw["summary"] == summary and raw["steps"] == steps and "display_truncated" not in raw
        assert shown == {**raw, "summary": shown_summary, "steps": shown_steps,
                         "display_truncated": sample != "at-byte-limit"}

    # Count the conversion work separately from the HTTP wire assertions.
    assert serialization == {
        "subagents": ([("native-task", "json")], [set()]),
        "child": ([("native-task", "json")], [set()]),
    }


@pytest.mark.parametrize("archived", [False, True], ids=["active", "archived"])
async def test_native_browser_pages_keep_work_matching_and_the_actual_forward_cursor(export_runtime, archived):
    db, manager, session, client, _, _ = export_runtime
    identity = {"request_id": "r", "attempt_id": "a", "native": {
        "thread_id": "child", "turn_id": "child-turn", "root_thread_id": "root", "root_turn_id": "root-turn"}}
    await db.append_message(session.id, 0, "system", "native_subagent", None,
        tool_input={"task_id": "child", "card_id": "original-card", "native_thread_id": "child", "native_turn_id": "child-turn", "status": "completed"},
        runtime_metadata=identity)
    body = "中文\\\"\n" * 12_000
    for seq in range(1, 101):
        await db.append_message(session.id, seq, "assistant", "text", body, runtime_metadata=identity)
    if archived:
        await manager.archive_session(session.id, replace=False)
    base = f"/api/sessions/{session.id}/native-details/0"
    original = (await client.get(base, params={"limit": 100})).json()
    assert original["next_after_seq"] == 100 and not original["has_more"]
    assert [row["seq"] for row in original["messages"]] == list(range(1, 101))
    assert all(row["content"] == body for row in original["messages"])
    first = (await client.get(base, params={"view": "browser", "limit": 100})).json()
    assert first["availability"] == "available" and first["has_more"]
    assert wire_size(first["messages"]) <= 2 * 1024 * 1024
    after = first["next_after_seq"]
    assert after == first["messages"][-1]["seq"] < 100
    second = (await client.get(base, params={"view": "browser", "after_seq": after, "limit": 100})).json()
    assert [row["seq"] for row in first["messages"] + second["messages"]] == list(range(1, 101))
    assert second["next_after_seq"] == second["messages"][-1]["seq"] == 100
    assert not second["has_more"]
    full = (await client.get(first["messages"][0]["detail_ref"])).json()
    assert full["content"] == body and full["runtime_metadata"]["native"]["thread_id"] == "child"
    assert (await client.get(base, params={"after_seq": 0, "view": "browser"})).status_code == 409


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-16-le", "utf-16-be",
                                      "utf-32", "utf-32-le", "utf-32-be"])
async def test_versioned_native_details_keep_body_and_cursor_for_blob_metadata(export_runtime, encoding):
    db, _, session, client, _, _ = export_runtime
    await db.update_session_field(session.id, backend="antigravity-cli")
    metadata = {"request_id": "请求🔎", "attempt_id": "attempt", "record": {
        "version": 1, "source": {"kind": "acp", "session_id": "child", "root_session_id": "root"},
        "work": {"card_id": "子任务🪶"},
    }}
    await db.append_message(session.id, 1, "system", "native_subagent", None, runtime_metadata=metadata)
    await db.append_message(session.id, 2, "assistant", "text", "First", runtime_metadata=metadata)
    await db.append_message(session.id, 3, "assistant", "text", "Later", runtime_metadata=metadata)
    base = f"/api/sessions/{session.id}/native-details"
    requests = ((1, {"limit": 1}), (1, {"after_seq": 2}), (2, {}))
    expected = [await client.get(f"{base}/{seq}", params=params) for seq, params in requests]
    assert all(response.status_code == 200 for response in expected)
    assert [entry["content"] for entry in expected[0].json()["messages"]] == ["First"]
    async with db.transaction(write=True) as tx:
        await tx.execute("UPDATE messages SET runtime_metadata=? WHERE session_id=? AND seq=2",
                         (json.dumps(metadata, ensure_ascii=False).encode(encoding), session.id))
        assert await tx.fetch_all("SELECT relation,value FROM message_runtime_relations "
                                  "WHERE session_id=? AND seq=2 AND relation IN ('card','unindexable')", (session.id,)) == [
            ("card", "子任务🪶")]
    for (seq, params), before in zip(requests, expected, strict=True):
        after = await client.get(f"{base}/{seq}", params=params)
        assert after.status_code == 200, after.text
        assert after.json() == before.json()


@pytest.mark.parametrize("encoding", [None, "utf-16-le"])
async def test_browser_page_and_detail_work_is_independent_of_unrelated_history(
    export_runtime, monkeypatch, record_testsuite_property, encoding,
):
    from server import runtime_record_reads
    from server.db import native_details
    from server.db.transaction import Transaction

    db, _, session, client, _, _ = export_runtime
    await db.update_session_field(session.id, backend="antigravity-cli")
    scope = {"request_id": "request", "attempt_id": "attempt"}
    root = {"kind": "acp", "session_id": "root", "root_session_id": "root"}
    tool = {**scope, "tool_call_id": "focus", "record": {"version": 1, "source": root}}
    await db.append_message(session.id, 1, "assistant", "tool_use", None, tool_name="ACP tool", runtime_metadata=tool)
    await db.append_message(session.id, 2, "tool", "tool_patch", {"mode": "update", "name": "invoke_subagent"},
                            runtime_metadata=tool)
    await db.append_message(session.id, 3, "system", "native_subagent", None, runtime_metadata=scope,
                            tool_input={"task_id": "focus", "card_id": "focus", "tool_call_id": "focus"})
    child = {**scope, "record": {"version": 1, "source": {**root, "session_id": "child"},
                                "work": {"card_id": "child-card"}}}
    await db.append_message(session.id, 4, "system", "native_subagent", None, runtime_metadata=child)
    await db.append_message(session.id, 5, "assistant", "text", "Selected child output", runtime_metadata=child)
    legacy_source = {"root_thread_id": "root", "root_turn_id": "root-turn", "thread_id": "legacy-child", "turn_id": "child-turn"}
    legacy = {**scope, "native": legacy_source}
    await db.append_message(session.id, 6, "system", "native_subagent", None, runtime_metadata=legacy,
                            tool_input={"task_id": "legacy-child", "card_id": "legacy-card", "status": "completed",
                                        "native_thread_id": "legacy-child", "native_turn_id": "child-turn"})
    await db.append_message(session.id, 7, "assistant", "text", "Selected legacy output", runtime_metadata=legacy)

    metrics: dict[str, int | float] = {}
    claims, strict_json, fetch_all = (runtime_record_reads.runtime_relation_keys,
                                     runtime_record_reads._runtime_json, Transaction.fetch_all)
    legacy_claims = native_details._legacy_claims

    def counted_claims(*args):
        metrics["metadata_parses"] += 1
        return claims(*args)

    def counted_strict(raw):
        if raw is not None:
            metrics["strict_json"] += 1
        return strict_json(raw)

    def counted_legacy(raw):
        metrics["metadata_parses"] += 1
        return legacy_claims(raw)

    async def timed_fetch_all(tx, *args, **kwargs):
        start = time.perf_counter()
        rows = await fetch_all(tx, *args, **kwargs)
        metrics["sql_ms"] += (time.perf_counter() - start) * 1_000
        metrics["rows"] += len(rows)
        return rows

    def count_steps():
        metrics["sqlite_steps"] += 100
        return 0

    await db.conn.create_function("octopus_runtime_relation_keys", 5, counted_claims, deterministic=True)
    monkeypatch.setattr(runtime_record_reads, "_runtime_json", counted_strict)
    monkeypatch.setattr(native_details, "_legacy_claims", counted_legacy)
    monkeypatch.setattr(Transaction, "fetch_all", timed_fetch_all)
    base = f"/api/sessions/{session.id}"
    operations = {
        "paging": f"{base}/messages?before_seq=4&limit=1&view=browser",
        "message detail": f"{base}/messages/2?view=browser",
        "native detail": f"{base}/native-details/4?view=browser&limit=1",
        "legacy body detail": f"{base}/native-details/7?view=browser&limit=1",
        "legacy card detail": f"{base}/native-details/6?view=browser&limit=1",
    }
    baseline = {}
    previous = 0
    for total in (0, 1_000, 10_000):
        write_ms = 0.0
        if total:
            async with db.transaction(timeout=60) as tx:
                start = time.perf_counter()
                def extra_tool(seq):
                    raw = json.dumps({**tool, "tool_call_id": f"unrelated-{seq}"})
                    return session.id, seq + 10, raw.encode(encoding) if encoding else raw

                await tx.execute_many(
                    "INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
                    "VALUES(?,?,'tool','tool_patch','{\"mode\":\"snapshot\",\"name\":\"Unrelated\"}',?)",
                    (extra_tool(seq) for seq in range(previous, total)),
                )
                await tx.execute_many(
                    "INSERT INTO messages(session_id,seq,role,type,content,runtime_metadata) "
                    "VALUES(?,?,'assistant','text','\"Other thread\"',?)",
                    ((session.id, seq + 20_000, json.dumps({**legacy, "native": {**legacy_source, "thread_id": f"other-{seq}"}}))
                     for seq in range(previous, total)),
                )
                await tx.execute_many(
                    "INSERT INTO messages(session_id,seq,role,type,tool_input,runtime_metadata) "
                    "VALUES(?,?,'system','native_subagent',?,?)",
                    ((session.id, seq + 40_000, json.dumps({"task_id": "legacy-child", "card_id": "legacy-card",
                         "native_thread_id": "legacy-child", "native_turn_id": f"other-turn-{seq}"}),
                      json.dumps({**legacy, "native": {**legacy_source, "root_turn_id": f"other-root-{seq}",
                                                     "turn_id": f"other-turn-{seq}"}}))
                     for seq in range(previous, total)),
                )
            write_ms = (time.perf_counter() - start) * 1_000
        previous = total
        for operation, url in operations.items():
            metrics = dict(metadata_parses=0, strict_json=0, rows=0, sql_ms=0.0, sqlite_steps=0)
            await db.conn.set_progress_handler(count_steps, 100)
            tracemalloc.start()
            try:
                response = await client.get(url)
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
                await db.conn.set_progress_handler(None, 0)
            assert response.status_code == 200, response.text
            payload = response.json()
            if operation == "paging":
                assert payload["messages"][0]["acp_subagent_invocation"] is True
            elif operation == "message detail":
                assert payload["content"]["name"] == "invoke_subagent"
            elif operation == "native detail":
                assert payload["messages"][0]["content"] == "Selected child output"
            else:
                assert payload["messages"][0]["content"] == "Selected legacy output"
            if not total:
                baseline[operation] = metrics.copy()
            else:
                for key in ("metadata_parses", "strict_json", "rows"):
                    assert metrics[key] == baseline[operation][key]
                assert metrics["sqlite_steps"] <= baseline[operation]["sqlite_steps"] + 1_000
            report = json.dumps({"operation": operation, "unrelated": total, "encoding": encoding, **metrics,
                                 "write_lock_ms": round(write_ms, 3), "peak_python_bytes": peak}, sort_keys=True)
            record_testsuite_property("history_lookup", report)
