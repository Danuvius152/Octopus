import { beforeEach, expect, it, vi } from "vitest";
import { decodeWsEvent } from "./wsEvents";
import producers from "./wsProducerFixtures.json";
import projections from "./browserProjectionReplay.json";
import recording from "./recordingReplay.json";
import versionedReplies from "./versionedReplyReplay.json";
import importedReply from "./typedImportReplyReplay.json";
import { handleWsMessage } from "../hooks/useWebSocket";
import { applyTranscript, observeOlderMessages } from "./transcript";
import { sessions } from "./sessionList";
import { useSessionStore, type SessionInfo } from "../stores/sessionStore";

beforeEach(() => useSessionStore.setState(useSessionStore.getInitialState(), true));

it("accepts only bodyless hidden records with their original role and sequence", () => {
  for (const { event } of [projections.thinking, projections.tool_progress]) {
    expect(decodeWsEvent(event)).toEqual({ kind: "event", event });
    for (const change of [{ role: event.role === "tool" ? "assistant" : "tool" }, { record_type: "tool_result" },
      { seq: -1 }, { seq: 1.5 }, { seq: null }, { seq: 2 ** 53 }, { session_id: "" },
      { content: "body" }, { summary: "summary" }, { tool_input: {} }]) {
      expect(decodeWsEvent({ ...event, ...change }).kind).toBe("invalid");
    }
  }
});

it("rejects root, incomplete or payload-bearing child positions before they reserve a sequence", () => {
  const native = { thread_id: "child", turn_id: "step", root_thread_id: "root", root_turn_id: "turn" };
  const identity = { request_id: "r", attempt_id: "a", native };
  for (const runtime_metadata of [null, {}, { ...identity, summary: "private" }, { ...identity, request_id: "" },
    { ...identity, native: { ...native, thread_id: "root" } }, { ...identity, native: { ...native, turn_id: "" } },
    { ...identity, native: { ...native, content: "private" } }]) {
    expect(decodeWsEvent({ ...projections.thinking.event, runtime_metadata }).kind).toBe("invalid");
  }
  expect(decodeWsEvent({ ...projections.tool_progress.event, runtime_metadata: identity }).kind).toBe("invalid");
});

const delegationEvent = { type: "delegation_delivery", session_id: "parent", delegation: {
  delegation_id: "child", work_id: "work", sub_session_id: "child", parent_session_id: "parent",
  target_agent_id: "agent", target_agent_name: "Helper", request: "Work", state: "running",
  created_at: "now", finished_at: null, error: null,
} };
const creation = { type: "session_created", session_id: "new-child", session: {
  ...producers.session_unarchived.session, id: "new-child", origin: "delegation", parent_session_id: "parent",
} };

it("restores older sessions while rejecting unrecognized input actions", () => {
  const event = structuredClone(producers.session_unarchived);
  Reflect.deleteProperty(event.session, "input_action");
  expect(decodeWsEvent(event).kind).toBe("event");
  expect(decodeWsEvent({ ...event, session: { ...event.session, input_action: "untrusted" } }).kind).toBe("invalid");
  expect(decodeWsEvent({ ...event, session: { ...event.session, input_reason: "untrusted" } }).kind).toBe("invalid");
});

it("keeps a newer queue reason when a late status precedes its full snapshot", () => {
  handleWsMessage(creation);
  const session_id = creation.session_id;
  const status = { type: "status", session_id, status: "running", generation: "live", input_action: "queued" };
  const dispatch = { generation: "live", revision: 1, paused: false, active_request_id: null, active_operation: null, items: [] };
  handleWsMessage({ type: "dispatch_state", session_id, dispatch_state: dispatch });
  handleWsMessage({ ...status, revision: 4, input_reason: "earlier_delegation" });
  handleWsMessage({ ...status, revision: 3, input_reason: "earlier_message" });
  expect(useSessionStore.getState().sessions[0].input_reason).toBe("earlier_delegation");
  expect(useSessionStore.getState().dispatchStates[session_id].revision).toBe(1);
  handleWsMessage({ type: "dispatch_state", session_id, dispatch_state: { ...dispatch, generation: "restart" } });
  handleWsMessage({ ...status, generation: "restart", revision: 1, input_reason: "earlier_message" });
  handleWsMessage({ ...status, revision: 5, input_reason: "earlier_delegation" });
  expect(useSessionStore.getState().sessions[0].input_reason).toBe("earlier_message");
});

it("clears an earlier reason on a newer status without one", () => {
  handleWsMessage(creation);
  const status = { type: "status", session_id: creation.session_id, status: "running", generation: "service" };
  handleWsMessage({ ...status, revision: 2, input_action: "configuration_changed", input_reason: "tools_changed" });
  expect(useSessionStore.getState().sessions[0].input_reason).toBe("tools_changed");
  handleWsMessage({ ...status, revision: 3, input_action: "queued" });
  expect(useSessionStore.getState().sessions[0].input_reason).toBeNull();
});

it("adds an announced session once and preserves newer status and archive facts", () => {
  handleWsMessage(creation);
  expect(useSessionStore.getState().sessions).toEqual([creation.session]);
  handleWsMessage({ type: "status", session_id: creation.session_id, status: "running" });
  handleWsMessage(creation);
  expect(useSessionStore.getState().sessions).toEqual([{ ...creation.session, status: "running" }]);
  handleWsMessage({ type: "session_archived", old_session_id: creation.session_id, new_session_id: null });
  handleWsMessage(creation);
  expect(useSessionStore.getState().sessions).toEqual([]);
  expect(useSessionStore.getState().archivedSessions).toEqual([{ ...creation.session, status: "running", archived: true }]);
});

it("requires a complete delegation start identity and a textual native step trail", () => {
  const start = { type: "delegation_started", session_id: "parent", delegation_id: "child", work_id: "work" };
  expect(decodeWsEvent(start).kind).toBe("event");
  for (const field of ["session_id", "delegation_id", "work_id"]) {
    expect(decodeWsEvent({ ...start, [field]: "" }).kind).toBe("invalid");
  }
  expect(decodeWsEvent({ ...producers.subagent, steps: ["Command"] }).kind).toBe("event");
  expect(decodeWsEvent({ ...producers.subagent, steps: [{}] }).kind).toBe("invalid");
});

it("rejects invalid phases while allowing later phase evidence for the same round", () => {
  const phaseEvent = (phase: unknown) => ({ ...delegationEvent, delegation: { ...delegationEvent.delegation, phase } });
  for (const phase of ["constructor", "invented", {}, []]) {
    expect(decodeWsEvent(phaseEvent(phase)).kind).toBe("invalid");
  }
  expect(decodeWsEvent(phaseEvent(null)).kind).toBe("event");
  handleWsMessage(phaseEvent("starting"));
  expect(useSessionStore.getState().delegations.parent[0].phase).toBe("starting");
});

it.each(["running", "completed", "failed", "cancelled", "interrupted"])("decodes the %s delegation state", (state) => {
  const event = { ...delegationEvent, delegation: { ...delegationEvent.delegation, state } };
  expect(decodeWsEvent(event).kind).toBe("event");
});

it.each(["invented", "toString", null, 3])("rejects an invalid WS delegation state %s", (state) => {
  const event = { ...delegationEvent, delegation: { ...delegationEvent.delegation, state } };
  expect(decodeWsEvent(event).kind).toBe("invalid");
});

it.each(["stash@{0}", "a".repeat(40)])("preserves recovery reference %s without resolving a moving selector", (stash_ref) => {
  const event = { ...producers.session_unarchived, session: { ...producers.session_unarchived.session,
    fork_revert_record: { ran: true, files: ["a.py"], stash_ref, status: "completed", refused_reason: null, error: null } } };
  expect(decodeWsEvent(event)).toMatchObject({ kind: "event", event: { session: { fork_revert_record: { stash_ref } } } });
});

// test_ws_contract.py runs the Python constructors and checks this same file;
// the Owner's structured outcome has its independent recordingReplay producer.
it.each(Object.entries(producers))("decodes the real %s producer with additive fields", (_sample, event) => {
  expect(decodeWsEvent({ ...event, future_field: true })).toMatchObject({ kind: "event", event: { type: event.type } });
});

it("applies the real partial archive frame as shared activity and a successor relationship", () => {
  const frame = producers.session_archived_partial;
  const source = { ...producers.session_unarchived.session, id: frame.old_session_id } as SessionInfo;
  useSessionStore.setState({ sessions: [source], activeSessionId: source.id });
  const tracked = sessions.observe(source.id, useSessionStore.getState(), "archive");
  try {
    handleWsMessage(frame);
    const state = useSessionStore.getState();
    expect(sessions.archiveActivity(source.id, tracked.observation)).toEqual(frame.archive_result);
    expect(state.archivedSessions).toEqual([{ ...source, archived: true }]);
    expect(state.sessionSuccessors[source.id]).toBe(frame.new_session_id);
    expect(state.activeSessionId).toBe(source.id);
  } finally {
    tracked.finish();
  }
});

it("checks the bounded ordering fields on an attempt start", () => {
  const frame = producers.attempt_started;
  expect(decodeWsEvent({ ...frame, dispatch_order: { generation: "service", revision: 1 } }).kind).toBe("event");
  expect(decodeWsEvent({ ...frame, dispatch_order: { generation: "", revision: 1 } }).kind).toBe("invalid");
  expect(decodeWsEvent({ ...frame, dispatch_order: { generation: "service", revision: -1 } }).kind).toBe("invalid");
});

it.each([producers.recovery, producers.result])("checks $type activity before accepting its sequence", (frame) => {
  const activity = { attempt_id: frame.attempt_id, coverage: "root", unconfirmed_calls: 1,
    idle_limit_seconds: 1800, warning_seconds: 300, idle_policy_source: "profile", overall_limit_seconds: 0 };
  const valid = { ...frame, content: { ...frame.content, activity } };
  const before = useSessionStore.getState();
  for (const change of [{ unconfirmed_calls: -1 }, { attempt_id: "other" }]) {
    const invalid = { ...frame, content: { ...frame.content, activity: { ...activity, ...change } } };
    expect(decodeWsEvent(invalid).kind).toBe("invalid");
    handleWsMessage(invalid);
    expect(useSessionStore.getState()).toBe(before);
  }
  handleWsMessage(valid);
  const row = useSessionStore.getState().messages[frame.session_id][0];
  expect((row.outcome ?? row.recovery)?.activity).toEqual(activity);
});

it("keeps the original structured Owner outcome through the decoder and store", () => {
  expect(decodeWsEvent(recording.event).kind).toBe("event");
  handleWsMessage(recording.event);
  const message = useSessionStore.getState().messages[recording.event.session_id][0];
  expect(message.outcome).toMatchObject({ request_id: "recording-replay", status: "success" });
});

it.each(Object.entries(versionedReplies))("matches the reloaded %s versioned result after the real browser frames", (_case, sample) => {
  const terminal = sample.events.at(-1)!;
  const content = terminal.content;
  if (!content || typeof content !== "object") throw new Error("Expected the saved versioned result");
  const sid = terminal.session_id;
  for (const event of sample.events.slice(0, -1)) {
    expect(decodeWsEvent(event).kind).toBe("event");
    handleWsMessage(event);
  }
  expect(useSessionStore.getState().activeAttempts[sid]).toMatchObject({ request_id: terminal.request_id });
  const stateBefore = useSessionStore.getState();
  for (const invalid of [
    { ...terminal, terminal: false },
    { ...terminal, answer_promotions: [terminal.seq] },
    { ...terminal, content: { ...content, final_answer: { ...content.final_answer, version: 2 } } },
    { ...terminal, content: { ...content, final_answer: { ...content.final_answer, attempt_id: "other-attempt" } } },
    { ...terminal, content: { ...content, final_answer: { ...content.final_answer,
      source: { ...content.final_answer.source, message_id: "other-message" },
    } } },
    { ...terminal, tool_input: { attempt_context: { request_id: terminal.request_id, attempt_id: "other-attempt" } } },
  ]) {
    expect(decodeWsEvent(invalid).kind).toBe("invalid");
    handleWsMessage(invalid);
    expect(useSessionStore.getState()).toBe(stateBefore);
  }
  expect(decodeWsEvent(terminal).kind).toBe("event");
  handleWsMessage(terminal);
  handleWsMessage(terminal);
  const live = useSessionStore.getState();
  expect(live.activeAttempts[sid]).toBeUndefined();
  expect(live.streamingText[sid]).toBeUndefined();
  expect(Object.values(live.streamingItems[sid] ?? {})).toEqual([]);
  expect(live.messages[sid].filter((row) => row.type === "result")).toHaveLength(1);
  const select = () => useSessionStore.getState().messages[sid].map((row) => ({
    seq: row.seq, role: row.role, type: row.type, content: row.content,
    outcome: row.outcome, record: row.runtime_metadata?.record,
  }));
  const fromSocket = select();
  expect(applyTranscript(sid, sample)).toBe(true);
  expect(select()).toEqual(fromSocket);
});

it("rejects a versioned terminal that contradicts a loaded answer body", () => {
  const sample = versionedReplies.promoted;
  const terminal = sample.events.at(-1)!;
  if (!terminal.content || typeof terminal.content !== "object" || !terminal.runtime_metadata) {
    throw new Error("Expected a versioned result");
  }
  const sid = terminal.session_id;
  sample.events.slice(0, -1).forEach((event) => handleWsMessage(event));
  const source = { ...terminal.content.final_answer.source, message_id: "other-message" };
  const malformed = { ...terminal,
    content: { ...terminal.content, final_answer: { ...terminal.content.final_answer, source } },
    runtime_metadata: { ...terminal.runtime_metadata, record: { version: 1, source } },
  };
  const before = useSessionStore.getState();
  expect(decodeWsEvent(malformed).kind).toBe("event");
  handleWsMessage(malformed);
  expect(useSessionStore.getState()).toBe(before);
  handleWsMessage(terminal);
  expect(useSessionStore.getState().activeAttempts[sid]).toBeUndefined();
});

it("requires the original attempt on a versioned failure without an answer reference", () => {
  const terminal = versionedReplies.empty.events.at(-1)!;
  if (!terminal.content || typeof terminal.content !== "object" || !terminal.runtime_metadata) {
    throw new Error("Expected a versioned result");
  }
  const event = { ...terminal, content: { ...terminal.content, status: "failed", final_answer: null },
    runtime_metadata: { ...terminal.runtime_metadata, record: { version: 1, source: {
      kind: "acp", session_id: "session", root_session_id: "session",
    } } },
  };
  expect(decodeWsEvent(event).kind).toBe("event");
  const { operation, ...withoutOperation } = event.content;
  expect(operation).toBe("message");
  expect(decodeWsEvent({ ...event, content: withoutOperation }).kind).toBe("invalid");
  expect(decodeWsEvent({ ...event, tool_input: { attempt_context: {
    request_id: "other-request", attempt_id: event.attempt_id,
  } } }).kind).toBe("invalid");
});

it("installs mixed typed import history with the default message operation", () => {
  const sid = "typed-import";
  expect(applyTranscript(sid, importedReply)).toBe(true);
  const state = useSessionStore.getState();
  expect(state.messages[sid].map((row) => row.seq)).toEqual(importedReply.messages.map((row) => row.seq));
  const versioned = state.messages[sid].at(-1)!;
  expect(versioned.outcome).toMatchObject({ request_id: "versioned", operation: "message", status: "success" });
  expect(state.messages[sid].find((row) => row.seq === versioned.outcome?.final_answer?.message_seqs?.[0])).toMatchObject({
    content: "versioned", runtime_metadata: { record: { text_purpose: "final_answer" } },
  });
  expect(state.oldestSeq[sid]).toBe(importedReply.oldest_loaded_seq);
  expect(state.hasMoreMessages[sid]).toBe(importedReply.has_more_messages);
});

it("keeps the committed answer when a pre-terminal snapshot arrives after WS", () => {
  const sample = versionedReplies.promoted;
  const sid = sample.events.at(-1)!.session_id;
  sample.events.forEach((event) => handleWsMessage(event));
  const saved = useSessionStore.getState().messages[sid];
  expect(applyTranscript(sid, sample.before_terminal)).toBe(true);
  const rows = useSessionStore.getState().messages[sid];
  expect(rows.find((row) => row.role === "assistant")?.runtime_metadata?.record?.text_purpose).toBe("final_answer");
  expect(rows.at(-1)?.outcome).toEqual(saved.at(-1)?.outcome);
});

it("rejects a pre-terminal snapshot with a non-text answer body before it reaches the store", () => {
  const sample = versionedReplies.promoted;
  const terminal = sample.events.at(-1)!;
  const sid = terminal.session_id;
  const original = useSessionStore.getState();
  const snapshot = sample.before_terminal;
  const malformed = { ...snapshot, messages: snapshot.messages.map((row) =>
    row.role === "assistant" ? { ...row, content: { bad: "invalid answer" } } : row) };
  expect(applyTranscript(sid, malformed)).toBe(false);
  expect(useSessionStore.getState()).toBe(original);
  expect(applyTranscript(sid, snapshot)).toBe(true);
  handleWsMessage(terminal);
  expect(useSessionStore.getState().messages[sid].find((row) => row.role === "assistant")).toMatchObject({
    content: "Verified answer", runtime_metadata: { record: { text_purpose: "final_answer" } },
  });
});

it.each(["terminal-first", "page-first"] as const)("validates a committed answer across an older page and WS (%s)", async (order) => {
  const sample = versionedReplies.promoted;
  const terminal = sample.events.at(-1)!;
  const sid = terminal.session_id;
  const beforeSeq = terminal.seq!;
  if (order === "terminal-first") {
    handleWsMessage(terminal);
    expect(applyTranscript(sid, { messages: sample.messages.slice(-1), next_message_seq: sample.next_message_seq,
      oldest_loaded_seq: beforeSeq, has_more_messages: true })).toBe(true);
  } else {
    // Start at the captured page's exclusive upper bound while its body is still absent.
    expect(applyTranscript(sid, { messages: [], next_message_seq: beforeSeq,
      oldest_loaded_seq: beforeSeq, has_more_messages: true })).toBe(true);
  }
  useSessionStore.setState({ token: "fixture" });
  const malformed = { ...sample.older_page, messages: sample.older_page.messages.map((row) =>
    row.role === "assistant" ? { ...row, content: { bad: "invalid answer" } } : row) };
  const fetchPage = vi.fn()
    .mockResolvedValueOnce(Response.json(malformed))
    .mockResolvedValueOnce(Response.json(sample.older_page));
  vi.stubGlobal("fetch", fetchPage);
  try {
    const original = useSessionStore.getState();
    expect(await observeOlderMessages(sid).done).toMatchObject({ state: "failed" });
    expect(useSessionStore.getState()).toBe(original);
    expect(await observeOlderMessages(sid).done).toEqual({ state: "merged", added: sample.older_page.messages.length });
    expect(fetchPage).toHaveBeenCalledWith(expect.stringContaining(`/messages?before_seq=${beforeSeq}&view=browser`), expect.anything());
  } finally {
    vi.unstubAllGlobals();
  }
  if (order === "page-first") handleWsMessage(terminal);
  const state = useSessionStore.getState();
  expect(state.oldestSeq[sid]).toBe(sample.older_page.oldest_loaded_seq);
  expect(state.hasMoreMessages[sid]).toBe(sample.older_page.has_more_messages);
  expect(state.messages[sid].find((row) => row.role === "assistant")).toMatchObject({
    content: "Verified answer", runtime_metadata: { record: { text_purpose: "final_answer" } },
  });
});

it.each([
  { kind: "codex", thread_id: "thread", root_thread_id: "thread", turn_id: "turn", root_turn_id: "turn" },
  { kind: "acp", session_id: "session", root_session_id: "session", input_group_id: "group" },
  { kind: "agy_transcript", session_id: "session", root_session_id: "session", input_group_id: "group", record_id: "record" },
])("accepts the original root identity of a versioned $kind result", (source) => {
  const terminal = versionedReplies.empty.events.at(-1)!;
  const content = terminal.content;
  if (!content || typeof content !== "object") throw new Error("Expected the saved versioned result");
  const event = { ...terminal, content: { ...content, final_answer: { ...content.final_answer, source } },
    runtime_metadata: { ...terminal.runtime_metadata, record: { version: 1, source } } };
  expect(decodeWsEvent(event).kind).toBe("event");
  const badSource = source.kind === "codex" ? { ...source, root_turn_id: "other" } : { ...source, turn_id: "synthetic" };
  expect(decodeWsEvent({ ...event, content: { ...event.content, final_answer: {
    ...event.content.final_answer, source: badSource,
  } } }).kind).toBe("invalid");
});

it("validates optional compact command evidence on the wire", () => {
  const event = (evidence: object) => ({
    type: "result", session_id: "session", terminal: true, content: {
      kind: "outcome", operation: "compact", status: "success", request_id: "compact",
      compact: { effect: "unknown", ...evidence },
    },
  });
  for (const valid of [{}, { command_completed: true, command_source: "fixture" },
    { command_completed: false }, { command_completed: null, command_source: null }]) {
    expect(decodeWsEvent(event(valid))).toMatchObject({ kind: "event", event: event(valid) });
  }
  for (const invalid of [{ command_completed: "true" }, { command_completed: 1 }, { command_source: {} }]) {
    expect(decodeWsEvent(event(invalid)).kind).toBe("invalid");
  }
});

it("accepts correlated ACP and Codex input evidence and rejects mixed transports", () => {
  const identity = { version: 1, attempt_id: "original-attempt", input_id: "follow-up", kind: "steer",
    connection_generation: "connection", rpc_id: "rpc", thread_id: "provider-session", state: "accepted" };
  const acp = { ...identity, transport: "antigravity-acp", owner_request_id: "owner",
    acceptance_source: "prompt_response", stop_reason: "end_turn" };
  const codex = { ...identity, transport: "codex-app-server", turn_id: "turn", target_turn_id: "turn",
    acceptance_source: "steer_response", controller: "not_needed", acknowledged: false };
  const frame = (input: unknown) => ({ type: "submission", session_id: "session", client_request_id: "browser",
    request_id: "follow-up", accepted: true, execution: { state: "running", delivery_state: "confirmed", state_version: 1,
      execution_owner_request_id: "owner", recoverable_input: true, native_inputs: [input] } });

  expect(decodeWsEvent(frame(acp))).toMatchObject({ kind: "event", event: frame(acp) });
  expect(decodeWsEvent(frame(codex))).toMatchObject({ kind: "event", event: frame(codex) });
  for (const input of [{ ...acp, transport: "unknown" }, { ...acp, controller: "not_needed" },
    { ...acp, owner_request_id: null }, { ...acp, rpc_id: null }]) {
    expect(decodeWsEvent(frame(input)).kind).toBe("invalid");
  }
});

it.each([
  null, [], "text", { type: "assistant_text", content: "No session" },
  { type: "assistant_text", session_id: "s", content: "Text", seq: -1 },
  { type: "assistant_text", session_id: "s", content: "Text", seq: "9" },
  { type: "question_request", session_id: "s", question_id: "q", questions: [{ question: "Q", options: ["Bad option"] }] },
  { type: "bg_completed", session_id: "s", task_id: "b", status: "invented", completed_at: null },
  { type: "wiki_job_changed", session_id: "s", vault_id: "v", job_id: "j", state_version: 0 },
  { type: "agent_deleted" }, { type: "application_deleted", application_id: 1 },
  { type: "session_unarchived", session_id: "s", session: { id: "s" } },
  { ...producers.agent_updated, agent: { ...producers.agent_updated.agent, pinned: "yes" } },
  { ...producers.application_updated, application: { ...producers.application_updated.application, status: "invented" } },
  { ...producers.subagent, runtime_metadata: { request_id: 4, attempt_id: "a" } },
  { ...producers.session_unarchived, session_id: "another-session" },
  { ...creation, session_id: "another-session" },
  { ...creation, session: { ...creation.session, archived: true } },
  { ...producers.agent_updated, agent_id: "another-agent" },
  { ...producers.agent_updated, type: "agent_archived", agent_id: "another-agent", agent: { ...producers.agent_updated.agent, archived: true } },
  { ...producers.agent_updated, type: "agent_archived" },
])("rejects malformed wire input: %j", (value) => {
  expect(decodeWsEvent(value).kind).toBe("invalid");
});

it("reports an unknown extension separately from an invalid supported event", () => {
  expect(decodeWsEvent({ type: "future_extension", seq: 100 })).toEqual({ kind: "unknown", type: "future_extension" });
});

it.each([
  { old_session_id: "other-old" }, { new_session_id: "other-new" },
  { archived: false }, { failure_stage: "publication" }, { failure_stage: ["schedule_rebinding"] }, { message: null },
])("rejects an archive result that contradicts its envelope or contract: %j", (changed) => {
  expect(decodeWsEvent({ type: "session_archived", old_session_id: "old", new_session_id: "new", name: "Successor",
    archive_result: { old_session_id: "old", new_session_id: "new", archived: true,
      failure_stage: "schedule_rebinding", message: "Storage unavailable", ...changed } }).kind).toBe("invalid");
});

it("feeds real producers into their original consumers", () => {
  const app = decodeWsEvent(producers.application_updated);
  if (app.kind !== "event" || app.event.type !== "application_updated") throw new Error("Expected an application update fixture");
  useSessionStore.setState({ applications: [{
    ...app.event.application, status: "ready", writer_exit_unconfirmed: false, pinned: false, latest_build: { state: "unknown", request_id: null, error: null },
  }] });
  handleWsMessage(producers.agent_updated);
  handleWsMessage(producers.application_updated);
  handleWsMessage(producers.assistant_text);
  expect(useSessionStore.getState().agents[0].id).toBe("agent");
  expect(useSessionStore.getState().applications[0]).toMatchObject({
    id: "application", status: "ready", pinned: false,
  });
  expect(useSessionStore.getState().messages.session[0].content).toBe("Complete text");
});
