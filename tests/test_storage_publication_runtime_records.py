"""Stored runtime records preserve original work, tool and answer identities."""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from server.db.schema import CURRENT_VERSION
from server.models import MessageExportPage
from server.routers.sessions import get_session
from server.runtime_record_reads import (
    RuntimeRecordError,
)
from server.storage_verification import verify_storage
from tests.storage_publication_support import (
    ACP_ROOT,
    retained_runtime_metadata,
    save_runtime_message,
)
from tests.storage_publication_support import installation as installation
from tests.storage_publication_support import versioned_runtime as versioned_runtime


@pytest.mark.parametrize("damage", [None, "cross-attempt-parent", "wrong-native-parent", "reassigned-card",
                                    "foreign-trigger", "parent-is-text"])
async def test_saved_work_observations_keep_card_scope_and_coverage(versioned_runtime, damage):
    installation, _, manager, owner = versioned_runtime
    parent = {"card_id": "parent", "trigger_tool_call_id": "spawn"}
    child = {"card_id": "child", "parent_card_id": "parent", "trigger_tool_call_id": "nested-spawn"}
    another = child | {"card_id": "next-card"}
    parent_source = ACP_ROOT | {"session_id": "native-parent"}
    child_source = ACP_ROOT | {"session_id": "native-child", "parent_session_id": "native-parent"}
    if damage == "wrong-native-parent":
        child_source["parent_session_id"] = "wrong-parent"
    observer = {"status": "interrupted", "stop_reason": "user_stop", "observation_status": "closed",
                "coverage": "partial", "close_reason": "stop", "last_activity_at": "2026-12-02T03:55:00Z",
                "truncated": True}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        attempt = "foreign-attempt" if damage == "cross-attempt-parent" else "attempt"
        save_runtime_message(stored, 3, "assistant", "tool_use", retained_runtime_metadata(
            ACP_ROOT, attempt="foreign-attempt" if damage == "foreign-trigger" else attempt, tool="spawn"))
        fake_parent = damage == "parent-is-text"
        save_runtime_message(stored, 4, "assistant" if fake_parent else "system",
                              "text" if fake_parent else "native_subagent", retained_runtime_metadata(
                                  parent_source, attempt=attempt, work=parent))
        save_runtime_message(stored, 5, "assistant", "tool_use", retained_runtime_metadata(
            parent_source, attempt=attempt, tool="nested-spawn", work=parent))
        save_runtime_message(stored, 6, "system", "native_subagent", retained_runtime_metadata(ACP_ROOT, work=child))
        save_runtime_message(stored, 7, "system", "native_subagent", retained_runtime_metadata(child_source, work=another))
        save_runtime_message(stored, 8, "system", "native_subagent", retained_runtime_metadata(child_source, work=child, observation=observer))
        save_runtime_message(stored, 9, "assistant", "text", retained_runtime_metadata(
            child_source | {"session_id": "wrong-child"} if damage == "reassigned-card" else child_source,
            work=child if damage == "reassigned-card" else another), content="Known child body")
    if damage is not None:
        with pytest.raises(RuntimeRecordError):
            await get_session(manager, "original", user_id=owner, view="full")
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
        return
    detail = await get_session(manager, "original", user_id=owner, view="full")
    assert detail.messages[-2].model_dump()["runtime_metadata"]["record"]["observation"] == observer
    assert detail.messages[-1].model_dump()["runtime_metadata"]["record"]["work"] == another
    assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION


@pytest.mark.parametrize("damage", [None, "orphan-update", "foreign-call-scope", "duplicate-snapshot",
                                     "duplicate-use", "duplicate-opening", "duplicate-result", "incomplete-snapshot"])
async def test_saved_tool_patch_has_one_complete_body_and_original_call(versioned_runtime, damage):
    installation, database, manager, owner = versioned_runtime
    metadata = retained_runtime_metadata(ACP_ROOT, tool="tool")
    snapshot = {"mode": "snapshot", "name": "Run", "raw_input": False, "raw_output": 0, "content": ["first"]}
    update = {"mode": "update", "name": None, "raw_output": "", "content": []}
    large = {"mode": "update", "raw_input": "x" * 25_000}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        if damage != "orphan-update":
            if damage == "incomplete-snapshot":
                snapshot.pop("name")
            if damage == "duplicate-opening":
                save_runtime_message(stored, 3, "assistant", "tool_use", metadata)
            else:
                save_runtime_message(stored, 3, "tool", "tool_patch", metadata, content=snapshot)
        if damage == "foreign-call-scope":
            metadata = retained_runtime_metadata(ACP_ROOT | {"input_group_id": "other"}, tool="tool")
        if damage == "duplicate-snapshot":
            update = snapshot
        save_runtime_message(stored, 4, "tool", "tool_patch", metadata, content=update)
        save_runtime_message(stored, 5, "tool", "tool_patch", metadata, content=large)
        if damage in {"duplicate-use", "duplicate-opening"}:
            save_runtime_message(stored, 6, "assistant", "tool_use", metadata)
        elif damage == "duplicate-result":
            save_runtime_message(stored, 6, "tool", "tool_result", metadata)
            save_runtime_message(stored, 7, "tool", "tool_result", metadata)
    if damage is not None:
        with pytest.raises(RuntimeRecordError):
            await get_session(manager, "original", user_id=owner, view="full")
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 4)
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
        return
    view = await get_session(manager, "original", user_id=owner, view="full")
    assert [row.model_dump()["content"] for row in view.messages[-3:]] == [snapshot, update, large]
    browser = await get_session(manager, "original", user_id=owner, view="browser")
    preview = browser.messages[-1].model_dump()
    assert preview["body_state"] == "preview"
    assert preview["runtime_metadata"]["tool_call_id"] == "tool"
    assert preview["detail_ref"] == "/api/sessions/original/messages/5"
    row = await database.read_message_detail("original", owner, 5)
    assert row.model_dump()["content"] == large
    export = await database.read_message_export("original", owner)
    assert MessageExportPage.model_validate_json(export.model_dump_json()).messages[-2].model_dump()["content"] == update
    assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION


@pytest.mark.parametrize("case", ["valid", "empty", "missing-seqs", "wrong-owner", "wrong-root", "wrong-group",
                                  "wrong-attempt", "child", "progress", "missing-body", "duplicate", "future",
                                  "implicit-terminal", "no-answer", "missing-group", "empty-missing-group",
                                  "duplicate-reference-key", "nonfinite-reference", "deep-reference"])
async def test_saved_final_reference_uses_original_terminal_and_body(versioned_runtime, case):
    installation, database, manager, owner = versioned_runtime
    body_source = {"child": ACP_ROOT | {"session_id": "child"},
                   "wrong-group": ACP_ROOT | {"input_group_id": "another"}}.get(case, ACP_ROOT)
    ref_source = (ACP_ROOT | {"session_id": "unproven", "root_session_id": "unproven"}
                  if case == "wrong-root" else ACP_ROOT)
    terminal_source = ACP_ROOT
    if case in {"missing-group", "empty-missing-group"}:
        ref_source = body_source = terminal_source = {"kind": "acp", "session_id": "root", "root_session_id": "root"}
    seqs = {"empty": [], "empty-missing-group": [], "wrong-root": [], "missing-body": [4], "duplicate": [3, 3], "future": [7],
            "implicit-terminal": [7]}.get(case, [3])
    answer = {"version": 1, "source": ref_source, "attempt_id": "attempt", "message_seqs": seqs}
    if case == "missing-seqs":
        del answer["message_seqs"]
    outcome = {"kind": "outcome", "status": "success", "request_id": "request", "final_answer": answer}
    if case == "implicit-terminal":
        del outcome["kind"]
        ref_source = body_source = ACP_ROOT | {"session_id": "foreign-root", "root_session_id": "foreign-root"}
        answer["source"] = ref_source
    if case == "no-answer":
        del outcome["final_answer"]
    context = {"request_id": "foreign" if case == "wrong-owner" else "request", "attempt_id": "attempt"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        purpose = "progress" if case in {"child", "progress", "no-answer"} else "final_answer"
        save_runtime_message(stored, 7 if case == "implicit-terminal" else 3, "assistant", "text", retained_runtime_metadata(
            body_source, attempt="foreign" if case == "wrong-attempt" else "attempt", text_purpose=purpose),
            content="Original body", inputs={"attempt_context": context})
        save_runtime_message(stored, 6, "system", "result", retained_runtime_metadata(terminal_source),
                              content=outcome, inputs={"attempt_context": context}, terminal="request")
        invalid_selection = {"duplicate-reference-key": '"message_seqs": [], "message_seqs": [3]',
                             "nonfinite-reference": '"message_seqs": [1e999]',
                             "deep-reference": '"message_seqs": ' + "[" * 990 + "3" + "]" * 990}.get(case)
        if invalid_selection is not None:
            raw = json.dumps(outcome).replace('"message_seqs": [3]', invalid_selection)
            stored.execute("UPDATE messages SET content=? WHERE session_id='original' AND seq=6", (raw,))
    result = await database.read_session_result("original", "request")
    if invalid_selection is not None:
        assert result.outcome is not None and result.outcome.status == "success"
    if case == "no-answer":
        assert result.missing == "answer_reference_missing" and result.fragments == ()
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
        return
    if case not in {"valid", "empty"}:
        assert result.missing in {"answer_reference_invalid", "terminal_invalid"}
        assert result.fragments == ()
        with pytest.raises(RuntimeRecordError):
            await get_session(manager, "original", user_id=owner, view="full")
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
        return
    assert result.missing is None
    assert result.fragments == (("Original body",) if case == "valid" else ())
    detail = await get_session(manager, "original", user_id=owner, view="full")
    assert detail.messages[-1].model_dump()["content"]["final_answer"] == answer
    assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION


@pytest.mark.parametrize(("role", "kind", "body"), [
    ("tool", "tool_patch", {"mode": "snapshot", "name": "Original"}),
    ("system", "native_compaction", {"mode": "update", "compaction_id": "observed", "during_resume": False, "status": "completed"}),
])
async def test_retained_patch_requires_its_versioned_source_at_every_boundary(versioned_runtime, role, kind, body):
    installation, database, manager, owner = versioned_runtime
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, role, kind, None, content=body)
    with pytest.raises(RuntimeRecordError):
        await get_session(manager, "original", user_id=owner, view="full")
    with pytest.raises(RuntimeRecordError):
        await database.read_message_export("original", owner)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


async def test_export_codec_rejects_damaged_versioned_tool_patch(versioned_runtime):
    from pydantic import ValidationError

    _, database, _, owner = versioned_runtime
    page = (await database.read_message_export("original", owner)).model_dump()
    assert MessageExportPage.model_validate(page).messages[0].type == "text"
    page["messages"].append({"role": "tool", "type": "tool_patch", "content": {"mode": "snapshot"},
                             "runtime_metadata": retained_runtime_metadata(ACP_ROOT, tool="tool")})
    with pytest.raises(ValidationError):
        MessageExportPage.model_validate(page)


async def test_openapi_accepts_an_export_with_patch_and_legacy_rows(versioned_runtime):
    from jsonschema import Draft202012Validator
    from pydantic import TypeAdapter, ValidationError

    from server.main import app
    from server.models import MessageRead

    installation, database, _, owner = versioned_runtime
    fixture = Path(__file__).parent / "fixtures" / "legacy-message-extension.json"
    opaque_legacy = json.loads(fixture.read_text(encoding="utf-8"))
    await database.append_message("original", 3, opaque_legacy["role"], opaque_legacy["type"], opaque_legacy["content"])
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 4, "tool", "tool_patch", retained_runtime_metadata(ACP_ROOT, tool="call"),
                              content={"mode": "snapshot", "name": "Tool", "raw_output": False})
    response = (await database.read_message_export("original", owner)).model_dump(mode="json")
    schema = app.openapi()
    route = schema["paths"]["/api/sessions/{session_id}/message-export"]["get"]
    body = route["responses"]["200"]["content"]["application/json"]["schema"]
    validator = Draft202012Validator({**body, "components": schema["components"]})
    validator.validate(response)
    patch = response["messages"][-1]
    route = schema["paths"]["/api/sessions/{session_id}/messages/{seq}"]["get"]
    body = route["responses"]["200"]["content"]["application/json"]["schema"]
    detail_validator = Draft202012Validator({**body, "components": schema["components"]})
    legacy_detail = (await database.read_message_detail("original", owner, 3)).model_dump(mode="json")
    assert {field: legacy_detail[field] for field in opaque_legacy} == opaque_legacy
    assert response["messages"][-2] == legacy_detail
    detail_validator.validate(legacy_detail)
    assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
    patch_without_source = {field: value for field, value in patch.items() if field != "runtime_metadata"}
    codex = {"kind": "codex", "thread_id": "root", "turn_id": "turn",
             "root_thread_id": "root", "root_turn_id": "turn", "phase": "final_answer"}
    tool_result = {**patch, "type": "tool_result", "content": "Saved tool result"}
    for valid in (
        tool_result,
        {**tool_result, "role": "assistant", "type": "tool_use"},
        {**tool_result, "runtime_metadata": None},
        {**patch, "runtime_metadata": retained_runtime_metadata(codex | {"item_id": "original"}, tool="call")},
    ):
        TypeAdapter(MessageRead).validate_python(valid)
        detail_validator.validate(valid)
        validator.validate({**response, "messages": [valid]})
    result_metadata = {key: value for key, value in tool_result["runtime_metadata"].items() if key != "tool_call_id"}
    invalid_tools = (
        {**tool_result, "role": "user"},
        {**tool_result, "role": "tool", "type": "tool_use"},
        {**tool_result, "runtime_metadata": result_metadata},
        {**tool_result, "runtime_metadata": {**result_metadata, "tool_call_id": None}},
        {**patch, "runtime_metadata": retained_runtime_metadata(codex, tool="call")},
    )
    for unbound in (patch_without_source, patch_without_source | {"runtime_metadata": None}, *invalid_tools):
        assert not detail_validator.is_valid(unbound)
        assert not validator.is_valid({**response, "messages": [unbound]})
        with pytest.raises(ValidationError):
            TypeAdapter(MessageRead).validate_python(unbound)
    for content in ({"mode": "snapshot", "raw_output": False}, {"mode": "snapshot", "name": None},
                    {"mode": "update"}, {"mode": "update", "content": None}):
        invalid = {**patch, "content": content}
        assert not detail_validator.is_valid(invalid)
        assert not validator.is_valid({**response, "messages": [invalid]})
    detail_validator.validate({**patch, "content": {"mode": "update", "raw_output": None}})
    detail_validator.validate({**patch, "content": {"mode": "update", "content": []}})
    patch["runtime_metadata"]["native"] = {"thread_id": "root", "turn_id": "turn",
        "root_thread_id": "root", "root_turn_id": "turn"}
    assert not validator.is_valid(response)
    assert not detail_validator.is_valid(patch)
    native = patch["runtime_metadata"]["native"]
    text = next(message for message in response["messages"] if message["type"] == "text")
    text["runtime_metadata"] = {"request_id": "", "attempt_id": "", "native": native}
    detail_validator.validate(text)
    validator.validate({**response, "messages": [text]})
    text["runtime_metadata"] = retained_runtime_metadata(ACP_ROOT)
    detail_validator.validate(text)
    acp_without_group = {key: value for key, value in ACP_ROOT.items() if key != "input_group_id"}
    agy = ACP_ROOT | {"kind": "agy_transcript", "record_id": "saved"}
    for source, valid in ((ACP_ROOT, True), (agy, True), (codex | {"item_id": "message"}, True),
                          (acp_without_group, False), (agy | {"input_group_id": None}, False),
                          (codex, False), (codex | {"item_id": "message", "phase": "commentary"}, False)):
        final_text = {**text, "role": "assistant",
                      "runtime_metadata": retained_runtime_metadata(source, text_purpose="final_answer")}
        assert detail_validator.is_valid(final_text) is valid
        assert validator.is_valid({**response, "messages": [final_text]}) is valid
    final_metadata = retained_runtime_metadata(ACP_ROOT, text_purpose="final_answer")
    for invalid in (
        {**text, "role": "user", "runtime_metadata": final_metadata},
        {**text, "role": "assistant", "content": {"text": "not original body"}, "runtime_metadata": final_metadata},
        {**patch, "runtime_metadata": {**final_metadata, "tool_call_id": "call"}},
        {**text, "runtime_metadata": retained_runtime_metadata(
            ACP_ROOT, observation={"status": "running", "observation_status": "open", "coverage": "partial"},
        )},
    ):
        checks = [detail_validator.is_valid(invalid), validator.is_valid({**response, "messages": [invalid]})]
        with pytest.raises(ValidationError):
            TypeAdapter(MessageRead).validate_python(invalid)
        assert checks == [False, False]
    for key in ("request_id", "attempt_id"):
        for message in (text, patch):
            invalid = {**message, "runtime_metadata": retained_runtime_metadata(ACP_ROOT, tool="call") | {key: ""}}
            assert not detail_validator.is_valid(invalid)
            assert not validator.is_valid({**response, "messages": [invalid]})
    text["runtime_metadata"]["native"] = native
    assert not detail_validator.is_valid(text)
    assert not validator.is_valid({**response, "messages": [text]})
    response["messages"][-1]["runtime_metadata"] = {"request_id": "request", "attempt_id": "attempt"}
    assert not validator.is_valid(response)


@pytest.mark.parametrize("shape", ["agy", "agy-turn", "acp-turn", "missing-metadata", "null-record", "explicit-nulls"])
async def test_terminal_details_and_export_share_the_typed_reference(versioned_runtime, shape):
    from jsonschema import Draft202012Validator
    from pydantic import TypeAdapter, ValidationError

    from server.main import app
    from server.models import MessageRead

    installation, database, manager, owner = versioned_runtime
    source = ACP_ROOT | {"kind": "agy_transcript", "record_id": "saved"}
    if shape in {"acp-turn", "explicit-nulls"}:
        source = ACP_ROOT
    metadata = retained_runtime_metadata(source)
    reference_source = source | {"turn_id": "synthetic"} if shape.endswith("-turn") else source
    if shape == "explicit-nulls":
        reference_source = source | {"parent_session_id": None}
    content = {"kind": "outcome", "request_id": "request", "status": "success",
               "final_answer": {"version": 1, "attempt_id": "attempt", "source": reference_source, "message_seqs": []}}
    if shape == "explicit-nulls":
        content["ticket_supplement"] = None
    if shape == "missing-metadata":
        metadata = None
    if shape == "null-record":
        metadata = {"request_id": "request", "attempt_id": "attempt", "record": None}
        content["final_answer"] = {"thread_id": "thread", "turn_id": "turn", "message_seqs": []}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "system", "result", metadata, content=content,
                              inputs={"attempt_context": {"request_id": "request", "attempt_id": "attempt"}}, terminal="request")

    schema = app.openapi()
    detail, export = [
        Draft202012Validator({
            **schema["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"],
            "components": schema["components"],
        })
        for path in ("/api/sessions/{session_id}/messages/{seq}", "/api/sessions/{session_id}/message-export")
    ]
    if shape.endswith("-turn") or shape in {"missing-metadata", "null-record"}:
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 3)
        with pytest.raises(RuntimeRecordError):
            await database.read_message_export("original", owner)
        previous_page = (await database.read_message_export("original", owner, limit=1)).model_dump(mode="json")
        row = {**previous_page["messages"][0], "role": "system", "type": "result",
               "seq": 3, "content": content, "runtime_metadata": metadata}
        with pytest.raises(ValidationError):
            TypeAdapter(MessageRead).validate_python(row)
        assert not detail.is_valid(row)
        assert not export.is_valid({**previous_page, "messages": [row]})
        legacy = {**row, "runtime_metadata": None, "content": {
            "kind": "outcome", "request_id": "request", "status": "success",
            "final_answer": {"thread_id": "thread", "turn_id": "turn", "message_seqs": []},
        }}
        TypeAdapter(MessageRead).validate_python(legacy)
        detail.validate(legacy)
        export.validate({**previous_page, "messages": [legacy]})
        if shape == "null-record":
            legacy_text = {**legacy, "role": "assistant", "type": "text", "content": "saved"}
            for candidate, valid in ((legacy_text, True), ({**legacy_text, "runtime_metadata": metadata}, False)):
                assert detail.is_valid(candidate) is valid
                assert export.is_valid({**previous_page, "messages": [candidate]}) is valid
    else:
        row = (await database.read_message_detail("original", owner, 3)).model_dump(mode="json")
        page = (await database.read_message_export("original", owner)).model_dump(mode="json")
        assert "terminal_request_id" not in row
        assert page["messages"][-1] == {**row, "terminal_request_id": "request"}
        assert row["content"] == content
        detail.validate(row)
        export.validate(page)
        browser = await get_session(manager, "original", user_id=owner, view="browser")
        assert browser.messages[-1].model_dump(mode="json")["content"] == content


@pytest.mark.parametrize(("status", "coverage", "truncated", "valid"), [
    ("unknown", "complete", False, True),
    ("unknown", "partial", True, True),
    ("running", "partial", False, False),
    ("unknown", "complete", True, False),
])
def test_work_observation_combinations_in_endpoint_schemas(status, coverage, truncated, valid):
    from jsonschema import Draft202012Validator
    from pydantic import TypeAdapter, ValidationError

    from server.main import app
    from server.models import MessageRead

    row = {"role": "system", "type": "native_subagent", "seq": 3, "attachments": [],
           "runtime_metadata": retained_runtime_metadata(
               ACP_ROOT, work={"card_id": "child"},
               observation={"status": status, "observation_status": "closed", "coverage": coverage, "truncated": truncated})}
    schema = app.openapi()
    detail = schema["paths"]["/api/sessions/{session_id}/messages/{seq}"]["get"]["responses"]["200"]["content"]["application/json"]
    export = schema["paths"]["/api/sessions/{session_id}/message-export"]["get"]["responses"]["200"]["content"]["application/json"]
    components = schema["components"]
    page = components["schemas"][export["schema"]["$ref"].split("/")[-1]]
    detail_validator = Draft202012Validator({**detail["schema"], "components": components})
    export_row_validator = Draft202012Validator({**page["properties"]["messages"]["items"], "components": components})
    assert detail_validator.is_valid(row) is valid
    assert export_row_validator.is_valid(row) is valid
    if valid:
        TypeAdapter(MessageRead).validate_python(row)
    else:
        with pytest.raises(ValidationError):
            TypeAdapter(MessageRead).validate_python(row)


@pytest.mark.parametrize(("kind", "child", "valid"), [
    ("tool_use", True, True),
    ("tool_use", False, False),
    ("text", False, False),
    ("result", False, True),
    ("result", True, False),
])
async def test_claude_work_and_terminal_require_their_original_subject(versioned_runtime, kind, child, valid):
    from jsonschema import Draft202012Validator
    from pydantic import TypeAdapter, ValidationError

    from server.main import app
    from server.models import MessageRead

    installation, database, _, owner = versioned_runtime
    root = {"kind": "claude", "session_id": "native-root"}
    worker = {**root, "agent_id": "worker"}
    source = worker if child else root
    terminal = kind == "result"
    work = {"card_id": "worker-card"}
    scope = {"request_id": "request", "attempt_id": "attempt"}
    if terminal:
        role = "system"
        metadata = retained_runtime_metadata(source)
        content = {"kind": "outcome", "status": "success", "request_id": "request"}
        inputs = {"attempt_context": scope}
    else:
        role = "assistant"
        metadata = (retained_runtime_metadata(source, work=work, tool="call") if kind == "tool_use"
                    else retained_runtime_metadata(source, work=work, text_purpose="progress"))
        content = "Saved child activity"
        inputs = None
    row = {"role": role, "type": kind, "seq": 4, "attachments": [], "content": content,
           "runtime_metadata": metadata, "tool_input": inputs}
    schema = app.openapi()
    detail = schema["paths"]["/api/sessions/{session_id}/messages/{seq}"]["get"]["responses"]["200"]["content"]["application/json"]
    export = schema["paths"]["/api/sessions/{session_id}/message-export"]["get"]["responses"]["200"]["content"]["application/json"]
    components = schema["components"]
    page = components["schemas"][export["schema"]["$ref"].split("/")[-1]]
    detail_validator = Draft202012Validator({**detail["schema"], "components": components})
    export_row_validator = Draft202012Validator({**page["properties"]["messages"]["items"], "components": components})
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='claude-code' WHERE id='original'")
        if not terminal:
            save_runtime_message(stored, 3, "system", "native_subagent", retained_runtime_metadata(worker, work=work))
        save_runtime_message(stored, 4, role, kind, metadata, content=content, inputs=inputs,
                              terminal="request" if terminal else None)
    if valid:
        TypeAdapter(MessageRead).validate_python(row)
        saved = (await database.read_message_detail("original", owner, 4)).model_dump(mode="json")
        exported = (await database.read_message_export("original", owner)).messages[-1].model_dump(mode="json")
        assert "terminal_request_id" not in saved
        identity = {"terminal_request_id": "request"} if terminal else {}
        assert exported == {**saved, **identity}
        detail_validator.validate(saved)
        export_row_validator.validate(exported)
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
    else:
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 4)
        with pytest.raises(RuntimeRecordError):
            await database.read_message_export("original", owner)
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
        assert not detail_validator.is_valid(row)
        assert not export_row_validator.is_valid(row)
        with pytest.raises(ValidationError):
            TypeAdapter(MessageRead).validate_python(row)


@pytest.mark.parametrize(("kind", "missing"), [
    ("native_subagent", None),
    ("native_subagent", "tool_input"),
    ("native_subagent", "native_thread_id"),
    ("native_subagent", "parent_thread_id"),
    ("native_subagent", "native_turn_id"),
    ("result", None),
    ("result", "tool_input"),
    ("result", "attempt_context"),
    ("result", "request_id"),
    ("result", "attempt_id"),
])
async def test_runtime_endpoints_require_work_and_attempt_evidence(versioned_runtime, kind, missing):
    from dataclasses import asdict

    from jsonschema import Draft202012Validator
    from pydantic import TypeAdapter, ValidationError

    from server.harness.codex_output import CodexNativeOutput
    from server.main import app
    from server.models import MessageRead

    installation, database, _, owner = versioned_runtime
    role, seq = "system", 3
    if kind == "native_subagent":
        output = CodexNativeOutput("request", "attempt", "root", "root-turn")
        pending, = output.observe("item/completed", {"threadId": "root", "turnId": "root-turn",
            "item": {"type": "subAgentActivity", "id": "spawn", "kind": "started", "agentThreadId": "child"}})
        inputs = asdict(pending.subagent)
        inputs.pop("runtime_metadata")
        metadata = retained_runtime_metadata(
            {"kind": "codex", **pending.runtime_metadata["native"]}, work={"card_id": pending.subagent.card_id},
        )
        content, terminal = None, None
        if missing == "native_turn_id":
            inputs[missing] = "child-turn"
        elif missing not in {None, "tool_input"}:
            inputs.pop(missing)
    else:
        context = {"request_id": "request", "attempt_id": "attempt"}
        if missing in {"request_id", "attempt_id"}:
            context.pop(missing)
        inputs = {"attempt_context": context, "rejected_input": None}
        if missing == "attempt_context":
            inputs.pop(missing)
        metadata = retained_runtime_metadata(ACP_ROOT)
        content = {"kind": "outcome", "status": "success", "request_id": "request"}
        terminal = "request"
    row = {"role": role, "type": kind, "seq": seq, "attachments": [], "content": content,
           "runtime_metadata": metadata}
    if missing == "tool_input":
        inputs = None
    else:
        row["tool_input"] = inputs
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        if kind == "native_subagent":
            stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        save_runtime_message(stored, seq, role, kind, metadata, content=content, inputs=inputs, terminal=terminal)
    schema = app.openapi()
    detail, export = [
        Draft202012Validator({
            **schema["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"],
            "components": schema["components"],
        })
        for path in ("/api/sessions/{session_id}/messages/{seq}", "/api/sessions/{session_id}/message-export")
    ]
    page = (await database.read_message_export("original", owner, limit=1)).model_dump(mode="json")
    if missing is None:
        TypeAdapter(MessageRead).validate_python(row)
        saved = (await database.read_message_detail("original", owner, seq)).model_dump(mode="json")
        exported = (await database.read_message_export("original", owner)).model_dump(mode="json")
        assert "terminal_request_id" not in saved
        identity = {"terminal_request_id": terminal} if terminal is not None else {}
        assert exported["messages"][-1] == {**saved, **identity}
        assert saved["tool_input"] == inputs
        detail.validate(saved)
        export.validate(exported)
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
    else:
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, seq)
        with pytest.raises(RuntimeRecordError):
            await database.read_message_export("original", owner)
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
        rows = [row, {**row, "tool_input": None}] if missing == "tool_input" else [row]
        for invalid in rows:
            assert not detail.is_valid(invalid)
            assert not export.is_valid({**page, "messages": [invalid]})
            with pytest.raises(ValidationError):
                TypeAdapter(MessageRead).validate_python(invalid)


def test_submission_status_schema_keeps_versioned_answer_references_out_of_legacy_branch():
    from jsonschema import Draft202012Validator
    from pydantic import ValidationError

    from server.main import app
    from server.models import TurnOutcome

    schema = app.openapi()
    route = schema["paths"]["/api/sessions/{session_id}/submissions/{client_id}"]["get"]
    response_schema = route["responses"]["200"]["content"]["application/json"]["schema"]
    submission = schema["components"]["schemas"][response_schema["$ref"].split("/")[-1]]
    terminal = next(field for field in submission["properties"].values()
                    if "TurnOutcome" in json.dumps(field))
    validator = Draft202012Validator({**terminal, "components": schema["components"]})
    legacy = {"thread_id": "root", "turn_id": "turn", "message_seqs": []}
    versioned = {"version": 1, "source": ACP_ROOT, "attempt_id": "attempt", "message_seqs": []}
    agy_source = ACP_ROOT | {"kind": "agy_transcript", "record_id": "saved"}
    outcome = {"kind": "outcome", "request_id": "request", "status": "success"}
    for answer in (legacy, versioned, versioned | {"source": agy_source, "message_seqs": [3, 7]}):
        record = {**outcome, "final_answer": answer}
        validator.validate(record)
        TurnOutcome.model_validate(record)
    acp_without_group = {key: value for key, value in ACP_ROOT.items() if key != "input_group_id"}
    for answer in (legacy | {"version": 2},
                   versioned | {"message_seqs": [3, 3]},
                   legacy | versioned | {"source": ACP_ROOT | {"turn_id": "synthetic"}},
                   versioned | {"source": acp_without_group},
                   versioned | {"source": acp_without_group | {"input_group_id": None}},
                   versioned | {"source": {"kind": "claude", "session_id": "root", "agent_id": "child"}},
                   versioned | {"source": acp_without_group | {"kind": "agy_transcript", "record_id": "saved"}}):
        record = {**outcome, "final_answer": answer}
        with pytest.raises(ValidationError):
            TurnOutcome.model_validate(record)
        assert not validator.is_valid(record)


@pytest.mark.parametrize(("kind", "same_card", "same_turn"), [
    ("text", False, True), ("tool_use", False, True), ("text", True, True), ("text", False, False),
])
async def test_codex_child_body_and_observation_share_card_identity(versioned_runtime, kind, same_card, same_turn):
    from dataclasses import asdict

    from server.harness.codex_output import CodexNativeOutput

    installation, database, _, owner = versioned_runtime
    output = CodexNativeOutput("request", "attempt", "root", "root-turn")
    pending, = output.observe("item/completed", {"threadId": "root", "turnId": "root-turn",
        "item": {"type": "subAgentActivity", "id": "spawn", "kind": "started", "agentThreadId": "child"}})
    payload = asdict(pending.subagent)
    payload.pop("runtime_metadata")
    card = {"card_id": pending.subagent.card_id}
    source = {"kind": "codex", "thread_id": "child", "turn_id": "child-turn",
              "root_thread_id": "root", "root_turn_id": "root-turn"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        save_runtime_message(stored, 3, "system", "native_subagent", retained_runtime_metadata(
            {"kind": "codex", **pending.runtime_metadata["native"]}, work=card), inputs=payload)
        save_runtime_message(stored, 4, "assistant", kind, retained_runtime_metadata(
            source | {"item_id": "body"}, tool="child-call" if kind == "tool_use" else None, work=card),
            content="Child progress")
        save_runtime_message(stored, 5, "system", "native_subagent", retained_runtime_metadata(
            source if same_turn else source | {"turn_id": "later"},
            work=card if same_card else {"card_id": "other"}))
    if not same_card and same_turn:
        for seq in (3, 4, 5):
            with pytest.raises(RuntimeRecordError):
                await database.read_message_detail("original", owner, seq)
        with pytest.raises(RuntimeRecordError):
            await database.load_messages("original", limit=1, newest_first=True)
        with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
            verify_storage(installation)
    else:
        for seq in (3, 4, 5):
            assert (await database.read_message_detail("original", owner, seq)).seq == seq
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION


@pytest.mark.parametrize("selected", [False, True])
async def test_versioned_result_validates_exact_selected_body_bytes(versioned_runtime, selected):
    installation, database, _, owner = versioned_runtime
    inputs = {"attempt_context": {"request_id": "request", "attempt_id": "attempt"}}
    answer = {"version": 1, "source": ACP_ROOT, "attempt_id": "attempt", "message_seqs": [4]}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "assistant", "text", retained_runtime_metadata(
            ACP_ROOT, attempt="older", text_purpose="progress"), content="Previous attempt")
        save_runtime_message(stored, 4, "assistant", "text", retained_runtime_metadata(
            ACP_ROOT, text_purpose="final_answer"), content="Original answer", inputs=inputs)
        save_runtime_message(stored, 5, "system", "result", retained_runtime_metadata(ACP_ROOT),
                              content={"kind": "outcome", "request_id": "request", "status": "success", "final_answer": answer},
                              inputs=inputs, terminal="request")
        stored.execute("UPDATE messages SET tool_input=? WHERE session_id='original' AND seq=?",
                       ("", 4) if selected else ('{"extension": NaN}', 3))
    result = await database.read_session_result("original", "request")
    if selected:
        assert result.missing == "answer_reference_invalid" and result.fragments == ()
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, 5)
    else:
        assert result.missing is None and result.fragments == ("Original answer",)
        assert (await database.read_message_detail("original", owner, 5)).seq == 5
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


async def test_off_page_terminal_cannot_supply_work_identity(versioned_runtime):
    installation, database, _, owner = versioned_runtime
    work = {"card_id": "child"}
    child = ACP_ROOT | {"session_id": "child"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        save_runtime_message(stored, 3, "system", "native_subagent", retained_runtime_metadata(ACP_ROOT, work=work))
        save_runtime_message(stored, 4, "system", "result", retained_runtime_metadata(child, work=work),
                              terminal="request", content={"kind": "outcome", "request_id": "request", "status": "success"},
                              inputs={"attempt_context": {"request_id": "request", "attempt_id": "attempt"}})
    with pytest.raises(RuntimeRecordError):
        await database.read_message_detail("original", owner, 3)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


@pytest.mark.parametrize("versioned_first", [False, True])
async def test_duplicate_answer_key_cannot_hide_the_versioned_reference(versioned_runtime, versioned_first):
    installation, database, _, owner = versioned_runtime
    legacy = {"thread_id": "root", "turn_id": "turn", "message_seqs": []}
    new = {"version": 1, "source": ACP_ROOT, "attempt_id": "attempt", "message_seqs": []}
    first, last = (new, legacy) if versioned_first else (legacy, new)
    raw = ('{"kind":"outcome","status":"success","request_id":"request","final_answer":'
           + json.dumps(first) + ',"final_answer":' + json.dumps(last) + "}")
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("INSERT INTO messages(session_id,seq,role,type,content,terminal_request_id) "
                       "VALUES('original',3,'system','result',?,'request')", (raw,))
    with pytest.raises(RuntimeRecordError):
        await database.read_message_detail("original", owner, 3)
    assert (await database.read_session_result("original", "request")).missing == "answer_reference_invalid"
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


@pytest.mark.parametrize("conflicting", [False, True])
async def test_ordinary_tool_call_keeps_its_codex_item_across_history_pages(versioned_runtime, conflicting):
    installation, database, _, owner = versioned_runtime
    source = {"kind": "codex", "thread_id": "root", "root_thread_id": "root", "turn_id": "turn", "root_turn_id": "turn"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        save_runtime_message(stored, 3, "assistant", "tool_use",
                              retained_runtime_metadata(source | {"item_id": "start"}, tool="call"))
        save_runtime_message(stored, 5, "tool", "tool_result",
                              retained_runtime_metadata(source | {"item_id": "different" if conflicting else "start"}, tool="call"))
    if not conflicting:
        for seq in (3, 5):
            assert (await database.read_message_detail("original", owner, seq)).seq == seq
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
        return
    for seq in (3, 5):
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, seq)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


@pytest.mark.parametrize("damage", ["root-trigger", "invalid-parent", "invalid-grandparent", "late-parent"])
async def test_saved_child_requires_the_original_parent_and_export_membership(versioned_runtime, damage):
    installation, database, _, owner = versioned_runtime
    related = damage != "root-trigger"
    parent = {"card_id": "parent", "trigger_tool_call_id": "missing-spawn"}
    child = {"card_id": "child", **({"parent_card_id": "parent"} if related else {"trigger_tool_call_id": "spawn"})}
    child_source = ACP_ROOT | {"session_id": "child", "parent_session_id": "native-parent"}
    parent_source = ACP_ROOT | {"session_id": "native-parent"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        if damage == "root-trigger":
            save_runtime_message(stored, 3, "assistant", "tool_use", retained_runtime_metadata(ACP_ROOT, tool="spawn"))
        if damage == "invalid-grandparent":
            grandparent_source = ACP_ROOT | {"session_id": "native-grandparent"}
            save_runtime_message(stored, 3, "system", "native_subagent", retained_runtime_metadata(
                grandparent_source, work={"card_id": "grandparent", "trigger_tool_call_id": "missing-spawn"}))
            save_runtime_message(stored, 4, "system", "native_subagent", retained_runtime_metadata(
                parent_source | {"parent_session_id": "native-grandparent"},
                work={"card_id": "parent", "parent_card_id": "grandparent"}))
        elif damage == "invalid-parent":
            save_runtime_message(stored, 4, "system", "native_subagent",
                                  retained_runtime_metadata(parent_source, work=parent))
        save_runtime_message(stored, 7, "system", "native_subagent", retained_runtime_metadata(child_source, work=child))
    if damage == "late-parent":
        page = await database.read_message_export("original", owner, limit=1)
        with closing(sqlite3.connect(installation.db_path)) as stored, stored:
            save_runtime_message(stored, 4, "system", "native_subagent",
                                  retained_runtime_metadata(parent_source, work={"card_id": "parent"}))
        assert (await database.read_message_detail("original", owner, 7)).seq == 7
        with pytest.raises(RuntimeRecordError):
            await database.read_message_export("original", owner, snapshot=page.snapshot, after_seq=page.next_after_seq)
        return
    with pytest.raises(RuntimeRecordError):
        await database.read_message_detail("original", owner, 7)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


@pytest.mark.parametrize("damage", [None, "other-item", "old-parent-turn", "duplicate-parent-card"])
async def test_nested_codex_cards_keep_the_original_parent_turn_and_spawn(versioned_runtime, damage):
    from dataclasses import asdict

    from server.harness.codex_output import CodexNativeOutput

    installation, database, _, owner = versioned_runtime
    output = CodexNativeOutput("request", "attempt", "root", "root-turn")
    output.observe("item/completed", {"threadId": "root", "turnId": "root-turn",
        "item": {"type": "subAgentActivity", "id": "first-spawn", "kind": "started", "agentThreadId": "parent"}})
    old_parent, = output.observe("turn/started", {"threadId": "parent", "turn": {"id": "previous"}})
    parent, = output.observe("turn/started", {"threadId": "parent", "turn": {"id": "current"}})
    pending, = output.observe("item/completed", {"threadId": "parent", "turnId": "current",
        "item": {"type": "subAgentActivity", "id": "nested-spawn", "kind": "started", "agentThreadId": "child"}})
    bound, = output.observe("turn/started", {"threadId": "child", "turn": {"id": "child-turn"}})
    trigger = "other" if damage == "other-item" else "spawn"
    parent_card = old_parent if damage == "old-parent-turn" else parent
    parent_id = "duplicate-parent" if damage == "duplicate-parent-card" else parent_card.subagent.card_id
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend='codex' WHERE id='original'")
        for seq, event in ((3, old_parent), (4, parent), (8, pending), (9, bound)):
            payload = asdict(event.subagent)
            payload.pop("runtime_metadata")
            source = {"kind": "codex", **event.runtime_metadata["native"]}
            work = {"card_id": event.subagent.card_id}
            if seq >= 8:
                work.update(parent_card_id=parent_id, trigger_tool_call_id=trigger)
                payload["tool_call_id"] = trigger
            save_runtime_message(stored, seq, "system", "native_subagent",
                                  retained_runtime_metadata(source, work=work), inputs=payload)
        if damage == "duplicate-parent-card":
            source = {"kind": "codex", **parent.runtime_metadata["native"]}
            save_runtime_message(stored, 7, "system", "native_subagent",
                                  retained_runtime_metadata(source, work={"card_id": parent_id}))
        for seq, call, item, event in ((5, "spawn", "nested-spawn", parent), (6, "other", "command", parent_card)):
            source = {"kind": "codex", **event.runtime_metadata["native"], "item_id": item}
            if damage == "old-parent-turn" and call == "spawn":
                source["turn_id"] = "previous"
                event = old_parent
            card_id = parent_id if damage == "duplicate-parent-card" and call == "spawn" else event.subagent.card_id
            save_runtime_message(stored, seq, "assistant", "tool_use", retained_runtime_metadata(
                source, tool=call, work={"card_id": card_id}))
    if damage is None:
        for seq in (8, 9):
            assert (await database.read_message_detail("original", owner, seq)).seq == seq
        assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION
        return
    for seq in (8, 9):
        with pytest.raises(RuntimeRecordError):
            await database.read_message_detail("original", owner, seq)
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)


@pytest.mark.parametrize(("backend", "source", "body_evidence"), [
    ("codex", {"kind": "codex", "thread_id": "thread", "turn_id": "turn",
               "root_thread_id": "thread", "root_turn_id": "turn"}, {"item_id": "body", "phase": "final_answer"}),
    ("claude-code", {"kind": "claude", "session_id": "session"}, {"message_id": "body"}),
    ("antigravity-cli", {"kind": "agy_transcript", "session_id": "session", "root_session_id": "session",
                         "record_id": "terminal", "input_group_id": "group"}, {"record_id": "body"}),
])
async def test_saved_final_reference_retains_provider_root_evidence(versioned_runtime, backend, source, body_evidence):
    installation, database, manager, owner = versioned_runtime
    answer = {"version": 1, "source": source, "attempt_id": "attempt", "message_seqs": [3]}
    outcome = {"kind": "outcome", "status": "interrupted", "request_id": "request", "final_answer": answer}
    context = {"request_id": "request", "attempt_id": "attempt"}
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute("UPDATE sessions SET backend=? WHERE id='original'", (backend,))
        save_runtime_message(stored, 3, "assistant", "text", retained_runtime_metadata(
            source | body_evidence, text_purpose="final_answer"), content="")
        save_runtime_message(stored, 4, "system", "result", retained_runtime_metadata(source),
                              content=outcome, inputs={"attempt_context": context}, terminal="request")
    result = await database.read_session_result("original", "request")
    assert result.fragments == ("",) and result.missing is None
    assert result.outcome.status == "interrupted"
    detail = await get_session(manager, "original", user_id=owner, view="full")
    assert detail.messages[-1].model_dump()["content"] == outcome
    assert verify_storage(installation)["main_format_version"] == CURRENT_VERSION


def test_runtime_record_decoding_parses_each_json_column_once(monkeypatch):
    import json as real_json

    from server import runtime_record_reads as reads

    calls: list[str | bytes] = []
    orig_loads = real_json.loads

    def counting_loads(s, *args, **kwargs):
        calls.append(s)
        return orig_loads(s, *args, **kwargs)

    monkeypatch.setattr(reads.json, "loads", counting_loads)

    # 1. Versioned message with "record" in runtime_metadata
    meta = real_json.dumps(retained_runtime_metadata(ACP_ROOT, tool="shell"))
    content = real_json.dumps({"command": "echo hi"})
    inputs = real_json.dumps({"cwd": "/tmp"})
    calls.clear()
    body, source, fields = reads.decode_message_runtime_fields("tool_use", content, meta, inputs)
    assert body == {"command": "echo hi"}
    assert source["record"]["source"]["kind"] == "acp"
    assert fields == {"cwd": "/tmp"}
    assert calls.count(content) == 1
    assert calls.count(meta) == 1
    assert calls.count(inputs) == 1

    # 2. Versioned result message (versioned via final_answer.version, no "record" in metadata)
    res_meta = real_json.dumps({"request_id": "req-1", "attempt_id": "att-1"})
    res_content = real_json.dumps({
        "kind": "outcome", "status": "success", "request_id": "req-1",
        "final_answer": {"version": 1, "source": ACP_ROOT, "attempt_id": "att-1", "message_seqs": [1]},
    })
    res_inputs = real_json.dumps({"attempt_context": {"request_id": "req-1", "attempt_id": "att-1"}})
    calls.clear()
    body, source, fields = reads.decode_message_runtime_fields(
        "result", res_content, res_meta, res_inputs, terminal_request_id="req-1",
    )
    assert body["final_answer"]["version"] == 1
    assert source["request_id"] == "req-1"
    assert fields["attempt_context"]["request_id"] == "req-1"
    assert calls.count(res_content) == 1
    assert calls.count(res_meta) == 1
    assert calls.count(res_inputs) == 1

    # 3. Legacy non-marked result message with tool_input
    leg_content = real_json.dumps({"status": "success", "request_id": "req-2"})
    leg_inputs = real_json.dumps({"note": "ordinary", "extra": [1, 2]})
    calls.clear()
    body, source, fields = reads.decode_message_runtime_fields(
        "result", leg_content, None, leg_inputs, terminal_request_id="req-2",
    )
    assert body == {"status": "success", "request_id": "req-2"}
    assert source is None
    assert fields == {"note": "ordinary", "extra": [1, 2]}
    assert calls.count(leg_content) == 1
    assert calls.count(leg_inputs) == 1

    # 4. runtime_fact_row(..., separate_answer=True) and read_saved_terminal parse metadata/inputs once
    fact_row = (4, "system", "result", res_content, res_meta, res_inputs, "req-1")
    calls.clear()
    fact = reads.runtime_fact_row(fact_row, separate_answer=True)
    assert fact["runtime_metadata"]["request_id"] == "req-1"
    assert calls.count(res_meta) == 1
    assert calls.count(res_inputs) == 1

    saved_row = (4, "system", "result", leg_content, res_meta, leg_inputs, "req-2", 0.0)
    calls.clear()
    saved = reads.read_saved_terminal(saved_row, "claude-code")
    assert saved["runtime_metadata"]["request_id"] == "req-1"
    assert saved["tool_input"] == {"note": "ordinary", "extra": [1, 2]}
    assert calls.count(res_meta) == 1
    assert calls.count(leg_inputs) == 1

    # 5. Negative / boundary preservation
    dup_meta = '{"request_id":"a","request_id":"b","record":{"version":1}}'
    with pytest.raises(RuntimeRecordError):
        reads.decode_message_runtime_fields("text", '"hi"', dup_meta, None)

    nan_content = '{"value":NaN}'
    with pytest.raises(RuntimeRecordError):
        reads.decode_message_runtime_fields("tool_use", nan_content, meta, None)

    leg_dup = '{"k":1,"k":2}'
    leg_body, _, _ = reads.decode_message_runtime_fields("text", leg_dup, None, None)
    assert leg_body == {"k": 2}

    # Empty string metadata on a versioned result remains rejected.
    with pytest.raises(ValueError):
        reads.decode_message_runtime_fields("result", res_content, "", res_inputs, terminal_request_id="req-1")

    # Literal JSON "null" metadata on a versioned result is parsed only once.
    calls.clear()
    body, source, fields = reads.decode_message_runtime_fields(
        "result", res_content, "null", res_inputs, terminal_request_id="req-1",
    )
    assert body["final_answer"]["version"] == 1
    assert source is None
    assert calls.count("null") == 1

    # native_compaction stays versioned even when runtime_metadata is missing or lacks "record".
    assert reads.is_versioned_runtime_fields("native_compaction", "{}", None) is True
    assert reads.is_versioned_runtime_fields("native_compaction", "{}", '{"request_id":"r1"}') is True
    with pytest.raises(RuntimeRecordError):
        reads.decode_message_runtime_fields("native_compaction", '{"a":1,"a":2}', None, None)


def _deep_json_text(depth: int = 100_000) -> str:
    return "[" * depth + "0" + "]" * depth


def test_validate_json_value_handles_deep_trees_iteratively_and_enforces_constraints():
    from server import runtime_record_reads as reads

    depth = 2000
    tree: object = 42
    for index in range(depth):
        if index % 2 == 0:
            tree = [tree]
        else:
            tree = reads._JsonObject([("k", tree)])
    result = reads._validate_json_value(tree, containers_left=depth + 1)
    cursor: object = result
    for index in range(depth - 1, -1, -1):
        if index % 2 == 0:
            assert isinstance(cursor, list) and len(cursor) == 1
            cursor = cursor[0]
        else:
            assert isinstance(cursor, dict) and list(cursor.keys()) == ["k"]
            cursor = cursor["k"]
    assert cursor == 42

    # Default nesting limit rejects overly deep JSON iteratively without RecursionError.
    with pytest.raises(RuntimeRecordError):
        reads._validate_json_value(tree)

    # Duplicate key buried deep still raises RuntimeRecordError.
    dup_tree: object = reads._JsonObject([("a", 1), ("a", 2)])
    for _ in range(depth):
        dup_tree = [dup_tree]
    with pytest.raises(RuntimeRecordError):
        reads._validate_json_value(dup_tree, containers_left=depth + 1)

    # Non-finite float buried deep still raises RuntimeRecordError.
    nan_tree: object = float("nan")
    for _ in range(depth):
        nan_tree = reads._JsonObject([("x", nan_tree)])
    with pytest.raises(RuntimeRecordError):
        reads._validate_json_value(nan_tree, containers_left=depth + 1)

    # _INVALID_JSON_VALUE buried deep still raises RuntimeRecordError.
    invalid_tree: object = reads._INVALID_JSON_VALUE
    for _ in range(depth):
        invalid_tree = [invalid_tree]
    with pytest.raises(RuntimeRecordError):
        reads._validate_json_value(invalid_tree, containers_left=depth + 1)

    # containers_left limit is enforced iteratively.
    with pytest.raises(RuntimeRecordError):
        reads._validate_json_value(reads._JsonObject([("a", [1])]), containers_left=1)
    assert reads._validate_json_value(reads._JsonObject([("a", [1])]), containers_left=2) == {"a": [1]}

    # Preserves insertion order for dicts and lists.
    ordered = reads._validate_json_value(
        reads._JsonObject([("z", 1), ("a", [3, 1, 2]), ("m", reads._JsonObject([("y", 2), ("x", 1)]))])
    )
    assert list(ordered.keys()) == ["z", "a", "m"]
    assert ordered["a"] == [3, 1, 2]
    assert list(ordered["m"].keys()) == ["y", "x"]


@pytest.mark.parametrize("versioned", [False, True])
def test_terminal_json_converts_deep_non_answer_recursion_error(versioned):
    from server import runtime_record_reads as reads

    deep = _deep_json_text()
    raw = '{"status":"success","extra":' + deep + "}"
    with pytest.raises(RuntimeRecordError):
        reads._terminal_json(raw, versioned=versioned)

    raw_answer = '{"status":"success","final_answer":' + deep + "}"
    _, fields = reads._terminal_json(raw_answer, versioned=versioned)
    assert fields["final_answer"] is reads._INVALID_JSON_VALUE


@pytest.mark.parametrize("payload_kind", ["unmarked", "native_response_evidence", "acp_resume_exit", "acp_input_group"])
def test_decode_terminal_input_converts_deep_recursion_error(payload_kind):
    from server import runtime_record_reads as reads

    deep = _deep_json_text()
    if payload_kind == "unmarked":
        raw = '{"extra":' + deep + "}"
        terminal_request_id = None
    elif payload_kind == "native_response_evidence":
        raw = '{"native_response_evidence":{"version":1},"extra":' + deep + "}"
        terminal_request_id = None
    elif payload_kind == "acp_resume_exit":
        raw = '{"acp_resume_exit":{"version":1},"extra":' + deep + "}"
        terminal_request_id = "req-1"
    else:
        raw = '{"acp_input_group":{"version":1},"extra":' + deep + "}"
        terminal_request_id = "req-1"
    with pytest.raises(RuntimeRecordError):
        reads.decode_terminal_input(raw, terminal_request_id=terminal_request_id)


@pytest.mark.parametrize("case", [
    "result_content",
    "text_content",
    "metadata",
    "result_inputs",
    "user_text_inputs",
    "tool_use_inputs",
])
def test_decode_message_runtime_fields_converts_deep_recursion_error(case):
    from server import runtime_record_reads as reads

    deep = _deep_json_text()
    if case == "result_content":
        args = ("result", '{"extra":' + deep + "}", None, None)
        kwargs = {"terminal_request_id": "req-1"}
    elif case == "text_content":
        args = ("text", '{"extra":' + deep + "}", None, None)
        kwargs = {}
    elif case == "metadata":
        args = ("text", '"ok"', '{"extra":' + deep + "}", None)
        kwargs = {}
    elif case == "result_inputs":
        args = ("result", '{"status":"success"}', None, '{"extra":' + deep + "}")
        kwargs = {"terminal_request_id": "req-1"}
    elif case == "user_text_inputs":
        args = ("text", '"hi"', None, '{"extra":' + deep + "}")
        kwargs = {"role": "user"}
    else:
        args = ("tool_use", '{"tool":"x"}', None, '{"extra":' + deep + "}")
        kwargs = {}
    with pytest.raises(RuntimeRecordError):
        reads.decode_message_runtime_fields(*args, **kwargs)


@pytest.mark.parametrize("marker", ["plain", "native_steer_group", "copied_input", "acp_history_observation"])
def test_decode_acp_group_user_input_converts_deep_recursion_error(marker):
    from server import runtime_record_reads as reads

    deep = _deep_json_text()
    if marker == "plain":
        raw = '{"extra":' + deep + "}"
    elif marker == "native_steer_group":
        raw = '{"native_steer_group":{},"extra":' + deep + "}"
    elif marker == "copied_input":
        raw = '{"copied_input":{},"extra":' + deep + "}"
    else:
        raw = '{"acp_history_observation":{"kind":"antigravity_history_installation"},"extra":' + deep + "}"
    with pytest.raises(RuntimeRecordError):
        reads.decode_acp_group_user_input(raw)


@pytest.mark.parametrize("field", ["raw", "metadata", "inputs"])
def test_read_saved_terminal_converts_deep_recursion_error(field):
    from server import runtime_record_reads as reads

    deep = _deep_json_text()
    raw = '{"status":"success"}'
    metadata = None
    inputs = None
    if field == "raw":
        raw = '{"extra":' + deep + "}"
    elif field == "metadata":
        metadata = '{"extra":' + deep + "}"
    else:
        inputs = '{"extra":' + deep + "}"
    row = (1, "system", "result", raw, metadata, inputs, "req-1", 0.0)
    with pytest.raises(RuntimeRecordError):
        reads.read_saved_terminal(row, "claude-code")


async def test_deep_tool_input_surfaces_runtime_record_error_not_recursion_error(versioned_runtime):
    installation, database, manager, owner = versioned_runtime
    deep = '{"extra":' + _deep_json_text() + "}"
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute(
            "INSERT INTO messages(session_id,seq,role,type,content,tool_input,terminal_request_id) "
            "VALUES('original',3,'system','result','{\"status\":\"success\"}',?,'req-deep')",
            (deep,),
        )
    with pytest.raises(RuntimeError, match="invalid versioned runtime record"):
        verify_storage(installation)
    with pytest.raises(RuntimeRecordError):
        await get_session(manager, "original", user_id=owner, view="full")
    with pytest.raises(RuntimeRecordError):
        await database.load_messages("original")


async def test_deep_user_text_tool_input_surfaces_runtime_record_error(versioned_runtime):
    installation, database, _, _ = versioned_runtime
    deep = '{"extra":' + _deep_json_text() + "}"
    with closing(sqlite3.connect(installation.db_path)) as stored, stored:
        stored.execute(
            "INSERT INTO messages(session_id,seq,role,type,content,tool_input) "
            "VALUES('original',3,'user','text','\"hi\"',?)",
            (deep,),
        )
    with pytest.raises(RuntimeRecordError):
        await database.load_messages("original")
