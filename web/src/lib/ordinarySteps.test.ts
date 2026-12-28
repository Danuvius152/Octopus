import { expect, it } from "vitest";
import type { Message } from "../stores/sessionStore";
import { nativeChatMessages } from "./nativeOutput";
import { flattenTranscriptRows, groupOrdinarySteps } from "./ordinarySteps";
import { normalizeMessage, type MessageInput } from "./turnOutcome";
import sample from "./agyReadProjection.json";
import { applyTranscript } from "./transcript";
import { useSessionStore } from "../stores/sessionStore";

// AGY 1.6.4, gemini-4-hydrogen/low, browser session view, 2026-12-27.
// Two real reads in reverse completion order. IDs remapped, payloads replaced.
const reads = (sample as unknown as MessageInput[]).map(normalizeMessage);
function project(saved: Message[]) {
  return groupOrdinarySteps(nativeChatMessages(saved), saved);
}

it("counts concurrent ACP reads in opening order even when only the output body is external", () => {
  const preview = reads.map(row => row.seq === 5 ? { ...row, body_state: "preview" as const,
    detail_ref: "/api/sessions/chat/messages/5", tool_patch: { mode: "update" as const },
    tool_patch_omitted: ["raw_output" as const, "content" as const] } : row);
  for (const saved of [reads, preview]) {
    const grouped = project(saved);
    const closed = flattenTranscriptRows(grouped, new Set());
    expect(closed).toHaveLength(1);
    expect(closed[0].group?.summary).toBe("Read 2");
    const open = flattenTranscriptRows(grouped, new Set([closed[0].group!.id]));
    expect(open.slice(1).map(row => row.tool_output_message?.seq)).toEqual([8, 6]);
    expect(grouped.positions.get(6)?.offset).toBe(1);
  }
});

function pair(seq: number, tool_name = "Read", item?: Record<string, unknown>): Message[] {
  const id = String(seq);
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: id,
    record: item ? undefined : { version: 1 as const, source: { kind: "claude" as const, session_id: "root" } },
    native: item ? { thread_id: "root", root_thread_id: "root", turn_id: "t", root_turn_id: "t", item_id: id } : undefined };
  return [
    { seq, role: "assistant", type: "tool_use", runtime_metadata, tool_name, tool_input: { file_path: "same" } },
    { seq: seq + 1, role: "tool", type: "tool_result", runtime_metadata, is_error: false,
      tool_input: item ? { native_item: { type: "commandExecution", status: "completed", id, ...item } } : undefined },
  ];
}

it("folds only paired native Claude reads, counts repeats and leaves both Bash receipts visible", () => {
  const saved = ["Read", "Read", "Glob", "Grep", "Bash", "Bash"].flatMap((name, i) => pair(2*i, name));
  const { rows } = project(saved);
  expect(rows.map(row => row.group?.summary ?? row.tool_name)).toEqual(["Read 2 · Listed 1 · Searched 1", "Bash", "Bash"]);
  expect(project(saved.map(row => ({ ...row, runtime_metadata: { ...row.runtime_metadata!, record: undefined } }))).rows).toHaveLength(6);
  const [a, failure] = pair(0);
  const [b, success] = pair(2);
  const retry = pair(5).map(row => ({ ...row, runtime_metadata: { ...a.runtime_metadata!, attempt_id: "b" } }));
  const overlap = [a, { seq: 1, role: "assistant" as const, type: "text", content: "first" }, b,
    { ...failure, seq: 3, is_error: true }, { ...success, seq: 4 }, ...retry];
  expect(project(overlap).rows.map(r => [r.seq, r.tool_output_message?.is_error]))
    .toEqual([[0, true], [1, undefined], [2, false], [5, false]]);
});

it.each(["native", "record"])("counts one Codex command per %s settlement, keeping manual and unconfirmed outcomes separate", mode => {
  const saved = [
    { exitCode: 0, commandActions: [{ type: "read" }, { type: "search" }] },
    { exitCode: 0, commandActions: [{ type: "listFiles" }] },
    { exitCode: 0, command: "pwd && echo ok" },
    { exitCode: 0, source: "userShell" }, { exitCode: 1 }, {}, { exitCode: "0" },
    { exitCode: 0, status: "failed" }, { exitCode: 0, id: "other" },
  ].flatMap((item, i) => pair(2*i, "Bash", item));
  const rows = mode === "native" ? saved : saved.map(row => {
    const { native, ...meta } = row.runtime_metadata!;
    return { ...row, runtime_metadata: { ...meta, record: { version: 1 as const,
      source: { ...native!, kind: "codex" as const, item_id: native!.item_id! } } } };
  });
  expect(project(rows).rows.map(r => r.group?.summary ?? r.seq))
    .toEqual(["Explored 1 · Listed 1 · Ran 1 command", 6, 8, 10, 12, 14, 16]);
  const conflicting = rows.slice(0, 4);
  conflicting[1] = { ...conflicting[1], runtime_metadata: rows[5].runtime_metadata };
  expect(project(conflicting).rows.some(row => row.group)).toBe(false);
});

it.each(["thinking", "text"])("respects a paged %s between commands while filling a gap", (type) => {
  const state = useSessionStore.getState;
  const command = (seq: number) => pair(seq, "Bash", { exitCode: 0 });
  const sid = "commands-" + type;
  const proof: Message = { role: "assistant", type: "thinking", body_state: "inline" };
  applyTranscript(sid, { messages: [...command(6537), { ...proof, seq: 6539 }, ...command(6540)],
    next_message_seq: 6542, oldest_loaded_seq: 6537, has_more_messages: true });
  const middle = type === "thinking" ? { ...proof, seq: 6536 } :
    { ...proof, type, seq: 6536, content: "Between commands" };
  const page = [...command(6531), { ...proof, seq: 6533 }, ...command(6534), middle];
  expect(state().prependMessages(sid, page, 6531, false, { window: state().messageWindows[sid], beforeSeq: 6537 }))
    .toEqual({ state: "merged", added: 6 });
  const { rows } = project(state().messages[sid]);
  expect(rows.map(row => row.group?.summary ?? row.content)).toEqual(type === "thinking" ?
    ["Ran 4 commands"] : ["Ran 2 commands", "Between commands", "Ran 2 commands"]);
});

it("requires real page coverage, and keeps visible ACP appends as boundaries at their saved positions", () => {
  const note = (seq: number): Message => ({ seq, role: "system", type: "text", content: "progress",
    runtime_metadata: { ...reads[0].runtime_metadata!, tool_call_id: undefined },
    tool_input: { acp_session_message: { message_id: "note", mode: "append" } } });
  const gap = reads.filter(row => row.seq !== 2);
  const context = reads.slice(1).map(row => row.seq === 2 ? { ...row, tool_context: [reads[0]] } : row);
  expect(project(context).rows).toHaveLength(2);
  expect(project(gap).rows).toHaveLength(2);
  expect(project([reads[0], { seq: 2, type: "tool_progress", role: "tool" }, ...reads.slice(2)]).rows).toHaveLength(1);
  expect(project([note(0), reads[0], note(2), ...reads.slice(2)]).rows.map(row => row.seq)).toEqual([0, 1, 3]);
});

it("rejects late ACP changes and missing evidence, including an externalized change descriptor", () => {
  const patch = reads[4];
  const late = { ...patch, seq: 9 };
  for (const row of [
    { ...late, tool_patch: { mode: "update" as const, name: "other_tool" } },
    { ...late, seq: 10 },
    { ...late, body_state: "preview" as const, detail_ref: "/api/sessions/chat/messages/9",
      tool_patch: { mode: "update" as const }, tool_patch_omitted: ["name" as const] },
    { ...late, tool_patch: { mode: "update" as const, content: [{ type: "diff" }] } },
    { ...late, tool_input: { _acp: { kind: "execute" } } },
    { ...late, tool_input: { _acp: { version: 1, kind: "read", content: [{ type: "diff" }] } } },
    { ...late, tool_context_deferred: true },
    // Both browser representations omit the entire oversized _acp descriptor
    // without a tool_preview_omitted flag (test_acp_read_patch_evidence_in_live_and_saved_previews).
    { ...late, body_state: "preview" as const, detail_ref: "/api/sessions/chat/messages/9",
      tool_patch: { mode: "update" as const }, tool_patch_omitted: ["content" as const], tool_input: {} },
  ]) expect(project([...reads, row]).rows).toHaveLength(2);
  const renamed = { ...late, tool_patch: { mode: "update" as const, name: "run_command" } };
  const restored = { ...late, seq: 10, tool_patch: { mode: "update" as const, name: "read_file" } };
  expect(project([...reads, renamed, restored]).rows).toHaveLength(2);
});

it("keeps 17 unnamed reads, commands and connectors separate even with completed read metadata", () => {
  // fake_agy.py emits 17 reads with a large body and no native name.
  for (const name of ["ACP tool", "command_status", "run_command", "mcp__files__read", "call_mcp_tool"]) {
    const saved = Array.from({ length: 17 }, (_, i) => [reads[0], reads[6], reads[7]].map((row, j) =>
      ({ ...row, seq: i*3+j, tool_name: name, runtime_metadata: { ...row.runtime_metadata!, tool_call_id: String(i) } }))).flat();
    expect(project(saved).rows).toHaveLength(17);
  }
});
