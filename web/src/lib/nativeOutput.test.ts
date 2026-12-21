import { beforeEach, expect, test } from "vitest";
import { handleWsMessage } from "../hooks/useWebSocket";
import { useSessionStore, type Message } from "../stores/sessionStore";
import { nativeAnswer, nativeCardKey, nativeCardState, nativeChatMessages, nativeDetailAnchor, nativeRootPreviews, nativeWorkPreviews, nativeWorkKey } from "./nativeOutput";
import { projectToolCall } from "./toolIdentity";
import { applyTranscript } from "./transcript";
import { foldAcpCompactions } from "./acpCompaction";

const identity = (thread: string) => ({ request_id: "r", attempt_id: "a", native: {
  thread_id: thread, turn_id: "t", item_id: "same", root_thread_id: "root", root_turn_id: "t",
} });

test("prepending older calls pairs only unambiguous results of the same attempt and native item", () => {
  const opening = (seq: number, call: string): Message => ({ role: "assistant", type: "tool_use", seq,
    tool_name: "Bash", tool_use_id: "provider", runtime_metadata: { ...identity("root"), tool_call_id: call } });
  const result = (seq: number, call: string): Message => ({ ...opening(seq, call), role: "tool", type: "tool_result",
    content: `output-${seq}` });
  const otherAttempt = result(7, "one");
  otherAttempt.runtime_metadata!.attempt_id = "retry";
  const otherItem = result(8, "two");
  otherItem.runtime_metadata!.native!.item_id = "other";
  const page = [result(5, "two"), result(6, "one"), otherAttempt, otherItem, result(9, "ambiguous"), result(10, "missing")];
  expect(nativeChatMessages(page)).toEqual(page);
  const older = [opening(1, "one"), opening(2, "two"), opening(3, "ambiguous"), opening(4, "ambiguous")];
  expect(nativeChatMessages([...older, ...page])).toEqual([
    { ...older[0], tool_output_message: page[1] }, { ...older[1], tool_output_message: page[0] },
    ...older.slice(2), ...page.slice(2),
  ]);
});

test("a current ACP observation replaces the previous foreground state and its reason", () => {
  const session = "child-state";
  const send = (seq: number, status: "cancelled" | "running", name: string, description: string) => handleWsMessage({
    type: "subagent", session_id: session, seq, task_id: "child", card_id: "card", status, description,
    stop_reason: status === "cancelled" ? "cancelled" : null, name, runtime_metadata: {
      request_id: "request", attempt_id: "attempt", record: {
        version: 1, source: { kind: "acp", session_id: "child", root_session_id: "root" },
        work: { card_id: "card" }, observation: { status, observation_status: "open", coverage: "partial",
          presentation: { name, description },
          ...(status === "cancelled" && { stop_reason: "cancelled" }) },
      },
    },
  });
  send(1, "cancelled", "First work", "Previous assignment");
  send(2, "running", "ACP child session", "");
  const store = useSessionStore.getState();
  const [cached] = Object.values(store.subagents[session]);
  expect(cached).toMatchObject({ status: "running", stop_reason: null, name: "ACP child session", description: "" });
  for (const live of [cached, undefined]) {
    expect(nativeCardState(store.messages[session], "card", live))
      .toMatchObject({ status: "running", stop_reason: null, name: "ACP child session", description: "" });
  }
});

test("ACP session messages replace or append content at the original transcript position", () => {
  const identity = { request_id: "request", attempt_id: "attempt", record: { version: 1 as const,
    source: { kind: "acp" as const, session_id: "root", root_session_id: "root", input_group_id: "group" } } };
  const patch = (seq: number, content: string, values: Record<string, unknown>): Message => ({
    role: "system", type: "text", seq, content, runtime_metadata: identity,
    tool_input: { acp_session_message: { message_id: "notice", ...values } },
  });
  const root: Message = { role: "assistant", type: "text", seq: 2, content: "Root answer" };
  const rows = nativeChatMessages([
    patch(1, "Previous wording", { mode: "patch", replace_content: true, recipient_session_id: "old" }), root,
    patch(3, "New wording", { mode: "patch", replace_content: true, recipient_session_id: null }),
    patch(4, " with context", { mode: "append" }),
  ]);
  expect(rows.map(({ seq, content }) => [seq, content])).toEqual([[1, "New wording with context"], [2, "Root answer"]]);
  expect(rows[0].tool_input?.acp_session_message).toMatchObject({ recipient_session_id: null });
});

test("ACP compaction patches keep their first position across pages, connections and live delivery", () => {
  const session = "compaction-pages";
  const patch = (seq: number, root: string, fields: Record<string, unknown>) => ({
    role: "system" as const, type: "native_compaction", seq, content: { compaction_id: "same", during_resume: false, ...fields },
    runtime_metadata: { request_id: `request-${seq}`, attempt_id: `attempt-${seq}`, record: { version: 1 as const,
      source: { kind: "acp" as const, session_id: root, root_session_id: root, connection_generation: `conn-${seq}` },
    } },
  });
  const append = (text: string) => ({ mode: "append", block: { type: "text", text } });
  const ordinary = { role: "assistant" as const, type: "text", seq: 2, content: "Ordinary reply" };
  applyTranscript(session, { messages: [
    ordinary, patch(3, "root", append("tail")),
    patch(4, "other-root", { mode: "update", status: "completed" }),
  ], next_message_seq: 5, oldest_loaded_seq: 2, has_more_messages: true });
  const rows = () => nativeChatMessages(useSessionStore.getState().messages[session]);
  const entity = rows()[1].compactionView!;
  expect(foldAcpCompactions(entity.records)).toEqual({ blocks: [{ type: "text", text: "tail" }] });
  const store = useSessionStore.getState();
  store.prependMessages(session, [patch(1, "root", append("First "))], 1, false, {
    window: store.messageWindows[session], beforeSeq: 2,
  });
  expect(rows().map(({ seq }) => seq)).toEqual([1, 2, 4]);
  expect(rows()[0].compactionView?.key).toBe(entity.key);
  const summary = (index = 0) => foldAcpCompactions(rows()[index].compactionView!.records);
  expect(summary().blocks.map((block) => block.text)).toEqual(["First ", "tail"]);

  const receive = (seq: number, fields: Record<string, unknown>) => {
    handleWsMessage({ ...patch(seq, "root", fields), session_id: session });
  };
  receive(5, { mode: "update", status: "in_progress", summary: [{ type: "text", text: "Replacement" }], error: "Previous error" });
  receive(6, append(" continues"));
  receive(7, { mode: "update", status: "completed", error: null });
  expect(summary()).toMatchObject({ status: "completed", error: null,
    blocks: [{ text: "Replacement" }, { text: " continues" }] });
  receive(8, { mode: "update", status: "completed", summary: [] });
  expect(rows().map(({ seq }) => seq)).toEqual([1, 2, 4]);
  expect(summary().blocks).toEqual([]);
  expect(rows()[1].content).toEqual("Ordinary reply");
  expect(summary(2).status).toBe("completed");
});

test("hidden root reasoning has no chat rows while transcript sequences and child observations survive", () => {
  const messages = [
    { role: "assistant" as const, type: "text", seq: 1, content: "Before" },
    ...["", "", "", "", "", "", "", "Retained reasoning"].map((content, index) => ({
      role: "assistant" as const, type: "thinking", seq: index + 2, content,
    })),
    { role: "assistant" as const, type: "thinking", seq: 10, content: "", runtime_metadata: identity("child") },
    { role: "assistant" as const, type: "text", seq: 11, content: "After" },
  ];
  applyTranscript("s", { messages, next_message_seq: 12, oldest_loaded_seq: 1, has_more_messages: false });
  const stored = useSessionStore.getState().messages.s;
  expect(nativeChatMessages(stored).map((row) => [row.type, row.seq])).toEqual([
    ["text", 1], ["native_subagent", 10], ["text", 11],
  ]);
  expect(stored).toEqual(messages);
  expect(useSessionStore.getState().lastAppliedSeq.s).toBe(11);
});

test("tool progress stays in the saved transcript without creating a chat row", () => {
  const messages: Message[] = [
    { role: "assistant", type: "tool_use", seq: 1, tool_use_id: "edit" },
    { role: "tool", type: "tool_progress", seq: 2, tool_use_id: "edit" },
    { role: "assistant", type: "text", seq: 3, content: "Finished the turn" },
  ];
  applyTranscript("s", { messages, next_message_seq: 4 });
  const stored = useSessionStore.getState().messages.s;
  expect(stored).toEqual(messages);
  expect(nativeChatMessages(stored).map(({ seq }) => seq)).toEqual([1, 3]);
});

test("late tool fields update the original card across socket, reload and older history", () => {
  const session = "tool-updates";
  const metadata = { request_id: "r", attempt_id: "a", tool_call_id: "call", record: { version: 1 as const,
    source: { kind: "acp" as const, session_id: "root", root_session_id: "root", input_group_id: "group" } } };
  const start = { role: "assistant" as const, type: "tool_use", seq: 2, tool_name: "ACP tool", runtime_metadata: metadata };
  const patch = { role: "tool" as const, type: "tool_patch", seq: 4, runtime_metadata: metadata,
    content: { mode: "update", name: "inspect", raw_input: [0, false, ""], raw_output: false, content: [] } };
  const show = () => nativeChatMessages(useSessionStore.getState().messages[session]).map((row) =>
    [row.seq, row.tool_name, row.tool_raw_input, row.tool_raw_output, row.tool_content]);
  applyTranscript(session, { messages: [start], next_message_seq: 3 });
  handleWsMessage({ ...patch, session_id: session });
  expect(show()).toEqual([[2, "inspect", [0, false, ""], false, []]]);
  handleWsMessage({ ...patch, seq: 5, session_id: session, content: { mode: "update", name: "wrong work" },
    runtime_metadata: { ...metadata, record: { ...metadata.record, source: { ...metadata.record.source, input_group_id: "other" } } } });
  expect(show()).toEqual([[2, "inspect", [0, false, ""], false, []]]);
  useSessionStore.setState(useSessionStore.getInitialState(), true);
  applyTranscript(session, { messages: [patch], next_message_seq: 5, oldest_loaded_seq: 4, has_more_messages: true });
  expect(show()).toEqual([[4, "inspect", [0, false, ""], false, []]]);
  const store = useSessionStore.getState();
  store.prependMessages(session, [start], 2, false, { window: store.messageWindows[session], beforeSeq: 4 });
  expect(show()).toEqual([[2, "inspect", [0, false, ""], false, []]]);
});

test("sealed root and child thinking blocks reject delayed previews independently", () => {
  const session = "thinking";
  const attempt = { request_id: "request", attempt_id: "attempt" };
  const source = { kind: "acp" as const, root_session_id: "root", session_id: "root" };
  const root = { ...attempt, record: { version: 1 as const, source } };
  const child = { ...attempt, record: { version: 1 as const,
    source: { ...source, session_id: "child", parent_session_id: "root" }, work: { card_id: "detail" } } };
  const delta = { type: "assistant_thinking_delta", session_id: session, runtime_metadata: root,
    content: "Root", tool_input: { provider: "antigravity-cli", thinking_block_id: "same-wire-block" } };
  const childDelta = { ...delta, content: "Child", runtime_metadata: child };
  useSessionStore.getState().setActiveAttempt(session, attempt);
  handleWsMessage(delta);
  handleWsMessage(childDelta);
  const previews = () => useSessionStore.getState().streamingItems[session];
  expect(Object.values(nativeRootPreviews(previews())).map((row) => row.content)).toEqual(["Root"]);
  expect(Object.values(nativeWorkPreviews(previews(), nativeWorkKey(child))).map((row) => row.content)).toEqual(["Child"]);
  handleWsMessage({ ...delta, type: "assistant_thinking", seq: 4 });
  handleWsMessage({ ...delta, content: "Root late" });
  expect(nativeRootPreviews(previews())).toEqual({});
  expect(Object.values(previews())).toHaveLength(1);
  handleWsMessage({ ...childDelta, type: "assistant_thinking", seq: 5 });
  handleWsMessage(childDelta);
  expect(previews()).toEqual({});
  expect(useSessionStore.getState().messages[session].map((row) => row.content)).toEqual(["Root", "Child"]);
  applyTranscript(session, { messages: [{ role: "assistant", type: "text", seq: 8, content: "New window" }],
    next_message_seq: 9, oldest_loaded_seq: 8, has_more_messages: true });
  expect(useSessionStore.getState().messages[session].map((row) => row.seq)).toEqual([8]);
  handleWsMessage(delta);
  handleWsMessage(childDelta);
  expect(previews() ?? {}).toEqual({});
  handleWsMessage({ ...childDelta, tool_input: { ...childDelta.tool_input, thinking_block_id: "next-block" } });
  expect(Object.values(previews())).toHaveLength(1);
});

test("snooze events retain their history identities across paging and replay without taking up chat rows", () => {
  const sessionId = "question-history";
  const snoozed = (seq: number, id: string): Message => ({ role: "system", type: "question_snoozed",
    seq, tool_use_id: id, content: "Automatic question expiry paused while you answer.",
    tool_input: { deadline: null, snoozed: true } });
  const recent: Message[] = [
    { role: "assistant", type: "question_request", seq: 10, tool_use_id: "current" },
    snoozed(11, "current"),
  ];
  const snapshot = { messages: recent, next_message_seq: 12, oldest_loaded_seq: 10, has_more_messages: true };
  applyTranscript(sessionId, snapshot);
  const window = useSessionStore.getState().messageWindows[sessionId];
  expect(useSessionStore.getState().prependMessages(sessionId, [
    snoozed(7, "previous"),
    { role: "user", type: "question_answer", seq: 8, tool_use_id: "previous", content: "Previous answer" },
    { role: "system", type: "question_closed", seq: 9, tool_use_id: "closed", content: "Previous closure" },
  ], 7, false, { window, beforeSeq: 10 })).toEqual({ state: "merged", added: 3 });

  const event = { type: "question_snoozed", session_id: sessionId, seq: 13,
    question_id: "next", deadline: null, snoozed: true };
  handleWsMessage(event);
  const live = useSessionStore.getState();
  expect(live.messages[sessionId].at(-1)).toMatchObject({ type: "question_snoozed", seq: 13, tool_use_id: "next" });
  expect(live.lastAppliedSeq[sessionId]).toBe(11);
  applyTranscript(sessionId, { ...snapshot, next_message_seq: 14, messages: [
    ...recent,
    { role: "assistant", type: "text", seq: 12, content: "Latest readable message" },
    snoozed(13, "next"),
  ] });
  handleWsMessage(event);
  const state = useSessionStore.getState();
  const stored = state.messages[sessionId];
  expect(nativeChatMessages(stored).map(({ seq }) => seq)).toEqual([8, 9, 10, 12]);
  expect(stored.map(({ seq }) => seq)).toEqual([7, 8, 9, 10, 11, 12, 13]);
  expect(stored.filter(({ type }) => type === "question_snoozed")).toEqual([
    snoozed(7, "previous"), snoozed(11, "current"), snoozed(13, "next"),
  ]);
  expect(state.messageWindows[sessionId]).toBe(window);
  expect(state.oldestSeq[sessionId]).toBe(7);
  expect(state.lastAppliedSeq[sessionId]).toBe(13);
  expect(state.hasMoreMessages[sessionId]).toBe(false);
});

test("a tool-only historical window exposes a saved child reference without inventing completion", () => {
  const messages = [{ role: "tool" as const, type: "tool_result", seq: 40, content: "Saved tool output", runtime_metadata: identity("child") }];
  const cards = nativeChatMessages(messages);
  expect(cards).toHaveLength(1);
  const card = nativeCardState(messages, cards[0].tool_input!.card_id as string)!;
  expect(card.status).toBe("unknown");
  expect(nativeDetailAnchor(messages, card)).toBe(40);
  expect(nativeDetailAnchor([
    { ...messages[0], seq: 38, runtime_metadata: { ...identity("child"),
      native: { ...identity("child").native, root_turn_id: "other-root-turn" } } },
    { ...messages[0], seq: undefined },
    ...messages,
  ], card)).toBe(40);
});

beforeEach(() => useSessionStore.setState({ messages: {}, streamingText: {}, streamingItems: {}, lastAppliedSeq: {}, activeAttempts: {} }));

test("a completed native item stays closed while other root and child items keep streaming", () => {
  handleWsMessage({ type: "attempt_started", session_id: "s", request_id: "r", attempt_id: "a" });
  applyTranscript("s", { messages: [{ role: "assistant", type: "text", seq: 5, content: "Root finished", runtime_metadata: identity("root") }],
    next_message_seq: 6 });
  handleWsMessage({ type: "assistant_delta", session_id: "s", content: "Stale root prefix", runtime_metadata: identity("root") });
  handleWsMessage({ type: "assistant_delta", session_id: "s", content: "Child with reused provider ID", runtime_metadata: identity("child") });
  handleWsMessage({ type: "assistant_delta", session_id: "s", content: "Following root item", runtime_metadata: {
    ...identity("root"), native: { ...identity("root").native, item_id: "next" },
  } });
  const state = useSessionStore.getState();
  expect(Object.values(state.streamingItems.s || {}).map((item) => item.content)).toEqual([
    "Child with reused provider ID", "Following root item",
  ]);
  expect(state.messages.s.map((row) => row.seq)).toEqual([5]);
});

test("identified deltas need an observed attempt while identity-free legacy streaming retains its rules", () => {
  useSessionStore.setState({ activeAttempts: {} });
  handleWsMessage({ type: "assistant_delta", session_id: "s", content: "Unobserved native attempt", runtime_metadata: identity("root") });
  expect(Object.values(useSessionStore.getState().streamingItems.s || {})).toEqual([]);
  useSessionStore.getState().setActiveAttempt("s", { request_id: "r", attempt_id: "a" });
  handleWsMessage({ type: "assistant_delta", session_id: "s", content: "Observed partial", runtime_metadata: identity("root") });
  useSessionStore.getState().setActiveAttempt("s", null);
  handleWsMessage({ type: "assistant_delta", session_id: "s", content: "Stale append", runtime_metadata: identity("root") });
  expect(Object.values(useSessionStore.getState().streamingItems.s || {}).map((item) => item.content)).toEqual(["Observed partial"]);
  handleWsMessage({ type: "assistant_delta", session_id: "s", content: "Legacy partial" });
  expect(useSessionStore.getState().streamingText.s?.content).toBe("Legacy partial");
  handleWsMessage({ type: "assistant_text", session_id: "s", seq: 1, content: "Legacy complete" });
  expect(useSessionStore.getState().streamingText.s).toBeUndefined();
  expect(useSessionStore.getState().messages.s[0].content).toBe("Legacy complete");
});

test("interleaved native items clear only their own streaming text without advancing snapshot coverage", () => {
  handleWsMessage({ type: "attempt_started", session_id: "s", request_id: "r", attempt_id: "a" });
  handleWsMessage({ type: "assistant_delta", session_id: "s", content: "ROOT", runtime_metadata: identity("root") });
  handleWsMessage({ type: "assistant_delta", session_id: "s", content: "CHILD", runtime_metadata: identity("child") });
  handleWsMessage({ type: "assistant_text", session_id: "s", seq: 11, content: "Child done", runtime_metadata: identity("child") });
  const store = useSessionStore.getState();
  expect(Object.values(store.streamingItems.s).map((value) => value.content)).toEqual(["ROOT"]);
  expect(store.streamingText.s).toBeUndefined();
  expect(store.messages.s[0].runtime_metadata?.native?.thread_id).toBe("child");
  expect(store.lastAppliedSeq.s).toBeUndefined();
  expect(store.messages.s.map((row) => row.seq)).toEqual([11]);
  handleWsMessage({ type: "assistant_text", session_id: "s", seq: 12, content: "Root done", runtime_metadata: identity("root") });
  expect(Object.values(useSessionStore.getState().streamingItems.s)).toEqual([]);
});

test("history pagination rebuilds native cards without child text leaking into main chat or lowering the high water", () => {
  const store = useSessionStore.getState();
  applyTranscript("s", { messages: [
    { role: "system", type: "native_subagent", seq: 7, runtime_metadata: identity("child"), tool_input: { task_id: "child", card_id: "c", status: "completed", native_thread_id: "child", native_turn_id: "t" } },
    { role: "assistant", type: "text", seq: 8, content: "Other attempt must stay out", runtime_metadata: { ...identity("child"), attempt_id: "other" } },
    { role: "assistant", type: "text", seq: 9, content: "Root", runtime_metadata: identity("root") },
  ], next_message_seq: 21, oldest_loaded_seq: 7, has_more_messages: true });
  store.prependMessages("s", [
    { role: "system", type: "native_subagent", seq: 1, runtime_metadata: identity("child"),
      tool_input: { task_id: "child", card_id: "c", name: "/root/reviewer", status: "running", native_thread_id: "child", native_turn_id: "t" } },
    { role: "assistant", type: "text", seq: 2, content: "Saved child", runtime_metadata: identity("child") },
  ], 1, false, { beforeSeq: 7, window: useSessionStore.getState().messageWindows.s });
  const state = useSessionStore.getState();
  expect(nativeChatMessages(state.messages.s).map((message) => message.seq)).toEqual([1, 8, 9]);
  const card = nativeCardState(state.messages.s, "c")!;
  expect(card).toMatchObject({ name: "/root/reviewer", status: "completed" });
  expect(nativeAnswer(card, undefined, state.messages.s).text).toBe("Saved child");
  expect(state.lastAppliedSeq.s).toBe(20);
  expect(state.messages.s.map((message) => message.seq)).toEqual([1, 2, 7, 8, 9]);
  const fakeTool = { role: "assistant" as const, type: "tool_use", runtime_metadata: identity("root") };
  expect(projectToolCall(fakeTool, [{ role: "tool", type: "tool_result", runtime_metadata: identity("root") }]).result).toBeUndefined();
});

test("a saved invocation without a child identity keeps its local summary and cannot borrow root or unbound body", () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt" };
  const card: Message = { role: "system", type: "native_subagent", seq: 1, runtime_metadata,
    tool_input: { task_id: "child", card_id: "c", status: "unknown", summary: "Original card summary" } };
  const messages: Message[] = [card, { role: "assistant", type: "text", seq: 2, runtime_metadata, content: "Root answer" }];
  const saved = nativeCardState(messages, "c")!;
  expect(nativeAnswer(saved, undefined, messages).text).toBe("Original card summary");
  expect(nativeDetailAnchor(messages, saved)).toBeUndefined();
});

test("an unproved invocation cannot claim a live helper by repeating its IDs in the payload", () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt" };
  const live = { task_id: "call", card_id: "call", tool_call_id: "call", name: "Live work",
    description: "", prompt: "", steps: [], status: "running" as const, summary: "Live summary", runtime_metadata };
  const opener: Message = { role: "assistant", type: "tool_use", seq: 1, tool_name: "invoke_subagent",
    runtime_metadata: { ...runtime_metadata, tool_call_id: "call" } };
  const saved: Message = { role: "system", type: "native_subagent", seq: 2, runtime_metadata,
    tool_input: { ...live, summary: "Local summary", acp_subagent_invocation: true } };
  const [tool, local] = nativeChatMessages([opener, saved], [live]);
  expect(tool.helper_cards).toHaveLength(1);
  expect(local).toBe(saved);
  expect(nativeCardState([opener, saved], "call", live, nativeCardKey(local))?.summary).toBe("Local summary");
});

test("an older card lacking provenance cannot hide a trusted ACP card or supply its status", () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt" };
  const opening: Message = { role: "assistant", type: "tool_use", seq: 1, tool_name: "invoke_subagent",
    runtime_metadata: { ...runtime_metadata, tool_call_id: "call", record: { version: 1,
      source: { kind: "acp", session_id: "root", root_session_id: "root" } } } };
  const old: Message = { role: "system", type: "native_subagent", seq: 2, runtime_metadata,
    tool_input: { card_id: "call", task_id: "old-task", summary: "Old local summary", status: "completed" } };
  const proved: Message = { role: "system", type: "native_subagent", seq: 3, runtime_metadata,
    acp_subagent_invocation: true, tool_input: { card_id: "call", task_id: "call", tool_call_id: "call", status: "unknown" } };
  const messages = [opening, old, proved];
  const [tool, local, attached] = nativeChatMessages(messages);
  expect(attached.helper_parent?.seq).toBe(tool.seq);
  expect(local).toBe(old);
  expect(nativeCardState(messages, "call", undefined, nativeCardKey(attached))).toMatchObject({ status: "unknown", summary: "" });
  expect(nativeCardState(messages, "call", undefined, nativeCardKey(local))).toMatchObject({
    status: "completed", summary: "Old local summary",
  });
});

test("only an explicitly dispatched ACP work replaces its invocation, regardless of arrival order", () => {
  const attempt = { request_id: "request", attempt_id: "attempt" };
  const child = (seq: number, id: string, session: string): Message => ({
    seq, role: "system", type: "native_subagent", runtime_metadata: { ...attempt, record: {
      version: 1, source: { kind: "acp", session_id: session, parent_session_id: "root", root_session_id: "root" },
      work: { card_id: id },
    } }, tool_input: { card_id: id, task_id: session, name: "Reader", status: "running",
      acp_dispatch_call: id === "another" ? "different-call" : "dispatch" },
  });
  const call = (seq: number, id: string, dispatch: string[]): Message => ({
    seq, role: "system", type: "native_subagent", runtime_metadata: attempt, acp_subagent_invocation: true,
    tool_input: { task_id: id, card_id: id, tool_call_id: id, name: "Reader", acp_dispatch: dispatch,
      acp_root: "root", description: "Read both", status: "unknown" },
  });
  const rows = [child(1, "one", "a"), call(2, "dispatch", []), call(3, "wait", []), child(4, "two", "b"),
    call(5, "dispatch", ["one", "two"]), child(6, "another", "a")];
  const ids = (messages: Message[]) => nativeChatMessages(messages).map(row => row.tool_input?.card_id);
  expect(ids(rows.slice(0, 4))).toEqual(["one", "dispatch", "wait", "two"]);
  expect(ids(rows)).toEqual(["one", "wait", "two", "another"]);
  expect(ids(rows.slice(4))).toEqual(["dispatch", "another"]);
  expect(ids([call(5, "dispatch", ["another"]), rows[5]])).toEqual(["dispatch", "another"]);
  const source = { kind: "acp" as const, session_id: "root", root_session_id: "root" };
  const runtime_metadata = { ...attempt, tool_call_id: "dispatch", record: { version: 1 as const, source } };
  const opening: Message = { type: "tool_use", role: "assistant", seq: 0, tool_name: "invoke_subagent", runtime_metadata };
  const correction: Message = { type: "tool_patch", role: "tool", seq: 7, runtime_metadata,
    tool_patch: { mode: "update", name: "read" } };
  const corrected = nativeChatMessages([opening, ...rows, correction]);
  expect(corrected[0].tool_name).toBe("read");
  expect(corrected[0].helper_invocation).toBeUndefined();
  expect(corrected.slice(1).map(row => row.tool_input?.card_id)).toEqual(["one", "dispatch", "wait", "two", "another"]);
  expect(ids([rows[0], { ...rows[4], runtime_metadata: { ...attempt, attempt_id: "other" } }])).toEqual(["one", "dispatch"]);
  expect(ids([rows[0], { ...rows[4], tool_input: { ...rows[4].tool_input, acp_root: "other" } }])).toEqual(["one", "dispatch"]);
  expect(ids([rows[0], { ...rows[4], acp_subagent_invocation: undefined }])).toEqual(["one", "dispatch"]);
});

test("a history window containing child text without its older status row still exposes the captured body as unconfirmed", () => {
  const messages = [{ role: "assistant" as const, type: "text", seq: 50, content: "Saved body", runtime_metadata: identity("child") }];
  const visible = nativeChatMessages(messages);
  expect(visible).toHaveLength(1);
  expect(visible[0].type).toBe("native_subagent");
  const card = nativeCardState(messages, visible[0].tool_input!.card_id as string)!;
  expect(card).toMatchObject({ status: "unknown", native_thread_id: "child", native_turn_id: "t" });
  expect(nativeAnswer(card, undefined, messages).text).toBe("Saved body");
  expect(messages[0].content).toBe("Saved body");
});

test("a snapshot card remains visible when a 200-row tool window excludes its anchor and is deduplicated when paged in", () => {
  const cache = [{ task_id: "child", card_id: "cached", native_thread_id: "child", native_turn_id: "t",
    status: "running" as const, name: "/root/helper", description: "working", summary: "", prompt: "", steps: [],
    runtime_metadata: identity("child") }];
  const window = Array.from({ length: 200 }, (_, index) => ({ role: "assistant" as const, type: "tool_use", seq: index + 100 }));
  const visible = nativeChatMessages(window, cache);
  expect(visible).toHaveLength(201);
  expect(visible[200].seq).toBeUndefined();
  expect(nativeCardState(window, "cached", cache[0])).toMatchObject({ status: "running", name: "/root/helper", native_turn_id: "t" });
  const paged = [{ role: "system" as const, type: "native_subagent", seq: 1, runtime_metadata: identity("child"),
    tool_input: { task_id: "child", card_id: "cached", native_thread_id: "child", native_turn_id: "t", status: "running" } }, ...window];
  expect(nativeChatMessages(paged, cache).filter((row) => row.type === "native_subagent")).toHaveLength(1);
});

test("a long child history reads snapshots once for matching and preserves their first match and display order", () => {
  const snapshots = Array.from({ length: 48 }, (_, index) => ({ task_id: `child-${index}`, card_id: `cached-${index}`,
    native_thread_id: `child-${index}`, native_turn_id: "t", status: "completed" as const, name: `Child ${index}`,
    description: "", summary: "", prompt: "", steps: [], runtime_metadata: identity(`child-${index}`) }));
  snapshots.push({ ...snapshots[47], card_id: "other-card-for-same-work" });
  const messages = Array.from({ length: 2_400 }, (_, seq) => ({ role: "assistant" as const, type: "text", seq,
    content: `Collected ${seq}`, runtime_metadata: identity(`child-${47 - seq % 48}`) }));
  let snapshotReads = 0;
  const runs = new Proxy(snapshots, {
    get(target, key, receiver) {
      if (typeof key === "string" && /^\d+$/.test(key)) snapshotReads++;
      return Reflect.get(target, key, receiver);
    },
  });
  expect(nativeChatMessages(messages, runs).map((row) => [row.seq, row.tool_input?.card_id])).toEqual(
    Array.from({ length: 48 }, (_, seq) => [seq, `cached-${47 - seq}`]));
  expect(snapshotReads).toBeLessThanOrEqual(snapshots.length * 2);
});

test("a new service generation clears partial items from the previous native connection", () => {
  useSessionStore.setState({ dispatchGeneration: "old-service", retiredDispatchGenerations: [], dispatchStates: {} });
  handleWsMessage({ type: "attempt_started", session_id: "s", request_id: "r", attempt_id: "a" });
  handleWsMessage({ type: "assistant_delta", session_id: "s", content: "Old partial", runtime_metadata: identity("child") });
  expect(Object.values(useSessionStore.getState().streamingItems.s).map((item) => item.content)).toEqual(["Old partial"]);
  useSessionStore.getState().applyDispatchState("s", { generation: "new-service", revision: 1, paused: false, active_request_id: null, active_operation: null, items: [] });
  expect(useSessionStore.getState().streamingItems).toEqual({});
});
