import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { VirtuosoMockContext } from "react-virtuoso";
import * as nativeOutput from "../lib/nativeOutput";
import browserSamples from "../lib/browserProjectionReplay.json";
import { useSessionStore, type Message, type SessionInfo, type SubagentRun } from "../stores/sessionStore";
import { handleWsMessage } from "../hooks/useWebSocket";
import { applySessionSnapshot } from "../lib/hydrateSession";
import { applyTranscript } from "../lib/transcript";
import { ChatView } from "./ChatView";
import { mockChatViewport } from "./chatViewport.test-support";

beforeEach(() => {
  mockChatViewport();
  sessionStorage.clear();
  useSessionStore.getState().setToken("");
  useSessionStore.setState({ activeSessionId: "foreground", mainView: "chat",
    sessions: [{ id: "foreground", name: "Foreground", status: "running", backend: "codex" } as SessionInfo],
    archivedSessions: [], agents: [], credentials: [],
    messages: { foreground: [{ role: "assistant", type: "text", content: "Saved foreground answer", seq: 0 }] },
    subagents: {}, streamingText: {}, streamingItems: {}, dispatchStates: {}, pendingQuestions: {},
    messageWindows: {}, lastAppliedSeq: {}, oldestSeq: {}, hasMoreMessages: {},
  });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it.each(["live", "snapshot", "snapshot without the first start"])("keeps one visible helper anchor with both tool observations in %s state", (mode) => {
  const sid = "foreground";
  const identity = { request_id: "request", attempt_id: "attempt", tool_call_id: "same-spawn" };
  const call = (seq: number, id: string, input: Message["tool_input"]): Message => ({
    role: "assistant", type: "tool_use", tool_name: "subagent:spawn_agent", seq,
    tool_use_id: id, tool_input: input, runtime_metadata: identity,
  });
  const rollout = call(1, "rollout", { agent_path: "/root/probe" });
  const stdout = call(3, "item_0", { prompt: "Read the original file" });
  const run: SubagentRun = { task_id: "child", tool_call_id: "same-spawn", tool_use_id: "rollout",
    name: "Native helper", description: "running probe", status: "running", prompt: "", summary: "", steps: [],
    runtime_metadata: identity };
  if (mode === "live") {
    for (const message of [rollout, stdout]) handleWsMessage({ type: "tool_use", session_id: sid, seq: message.seq,
      tool: message.tool_name, input: message.tool_input, tool_use_id: message.tool_use_id, runtime_metadata: identity });
    handleWsMessage({ type: "subagent", session_id: sid, ...run });
  } else {
    useSessionStore.getState().setMessages(sid, mode === "snapshot" ? [rollout, stdout] : [stdout]);
    useSessionStore.getState().setSubagents(sid, [run]);
  }
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  const toolRows = view.getAllByRole("button", { name: "subagent:spawn_agent" });
  expect(toolRows).toHaveLength(mode === "snapshot without the first start" ? 1 : 2);
  const anchors = view.container.querySelectorAll(".subagent-card");
  expect(anchors).toHaveLength(1);
  expect(anchors[0].closest(".msg-row")).toEqual(toolRows[0].closest(".msg-row"));
  fireEvent.click(toolRows.at(-1)!);
  expect(view.getByText(/Read the original file/)).toBeVisible();
});

it.each(["snapshot", "card-only window", "live"])("shows the AGY invocation gap once in a %s", (mode) => {
  const sessionId = "foreground";
  const metadata = { request_id: "request", attempt_id: "attempt" };
  const card: SubagentRun = { task_id: "call", card_id: "call", tool_call_id: "call", name: "AGY helper",
    status: "unknown", description: "", prompt: "", summary: "", steps: [] };
  const rows: Message[] = [{ role: "system", type: "native_subagent", seq: 2, runtime_metadata: metadata,
    acp_subagent_invocation: true, tool_input: card }];
  const tool: Message = { role: "assistant", type: "tool_use", seq: 1, tool_name: "invoke_subagent",
    runtime_metadata: { ...metadata, tool_call_id: "call", record: {
      version: 1, source: { kind: "acp", session_id: "root", root_session_id: "root" },
    } } };
  if (mode === "live") {
    handleWsMessage({ type: "tool_use", session_id: sessionId, seq: 1, tool: tool.tool_name, input: {},
      runtime_metadata: tool.runtime_metadata });
    handleWsMessage({ type: "subagent", session_id: sessionId, seq: 2, ...card, runtime_metadata: metadata,
      acp_subagent_invocation: true });
  } else {
    useSessionStore.getState().setMessages(sessionId, mode === "snapshot" ? [tool, ...rows] : rows);
    useSessionStore.getState().setSubagents(sessionId, [{ ...card, runtime_metadata: metadata }]);
  }
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  for (const button of view.getAllByRole("button", { name: /AGY helper.*unconfirmed/ })) fireEvent.click(button);
  expect(view.getAllByText(/Local transcript supplement is unavailable/)).toHaveLength(1);
  if (mode !== "card-only window") expect(view.getByRole("button", { name: "invoke_subagent" })).toBeVisible();
});

it("keeps the open helper at the same tool row when its saved card enters through pagination", () => {
  const sessionId = "foreground";
  const identity = { request_id: "request", attempt_id: "attempt" };
  const toolIdentity = { ...identity, tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const opening = { role: "assistant" as const, type: "tool_use", seq: 0, tool_name: "invoke_subagent",
    runtime_metadata: toolIdentity };
  const result: Message = { role: "tool", type: "tool_result", seq: 2, content: "Tool returned", is_error: true,
    runtime_metadata: toolIdentity, tool_context: [opening] };
  const card: SubagentRun = { task_id: "call", card_id: "call", tool_call_id: "call", name: "AGY helper",
    status: "failed", description: "", prompt: "", summary: "Retained answer", steps: [], runtime_metadata: identity };
  const { runtime_metadata, ...fields } = card;
  const saved: Message = { role: "system", type: "native_subagent", seq: 1, runtime_metadata,
    acp_subagent_invocation: true, tool_input: fields };
  applyTranscript(sessionId, { messages: [result], oldest_loaded_seq: 2, next_message_seq: 3, has_more_messages: true });
  useSessionStore.getState().setSubagents(sessionId, [card]);

  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  const helper = view.getByRole("button", { name: /AGY helper/ });
  fireEvent.click(helper);
  const reading = view.getByText("Retained answer").firstChild!;
  const selection = document.getSelection()!;
  selection.setBaseAndExtent(reading, 0, reading, 8);
  try {
    act(() => {
      const store = useSessionStore.getState();
      const basis = { window: store.messageWindows[sessionId], beforeSeq: 2 };
      expect(store.prependMessages(sessionId, [saved], 1, false, basis)).toEqual({ state: "merged", added: 1 });
    });

    expect(view.container.querySelectorAll(".subagent-card")).toHaveLength(1);
    expect(view.getByRole("button", { name: /AGY helper/ })).toBe(helper);
    expect(helper).toHaveAttribute("aria-expanded", "true");
    expect(selection.anchorNode).toBe(reading);
    expect(selection.toString()).toBe("Retained");
    expect(view.getByRole("button", { name: "invoke_subagent" })).toBeVisible();
    expect(view.getByText("Parent call: failed · Child work: unconfirmed")).toBeVisible();
    expect(view.getByText(/Local transcript supplement is unavailable/)).toBeVisible();
  } finally {
    selection.removeAllRanges();
  }
});

it("keeps same-ID tool attempts and multiple workers independent through refresh and a late update", () => {
  const sessionId = "foreground";
  const first = { request_id: "request", attempt_id: "first", tool_call_id: "reused" };
  const second = { ...first, attempt_id: "second" };
  const opener = (seq: number, runtime_metadata: typeof first): Message => ({
    role: "assistant", type: "tool_use", seq, tool_name: "subagent:spawn_agent", tool_use_id: "raw-reused", runtime_metadata,
  });
  const run = (runtime_metadata: typeof first, task_id: string, name: string): SubagentRun => ({
    task_id, tool_call_id: "reused", runtime_metadata, name,
    status: "running", description: "", prompt: "", summary: "", steps: [],
  });
  const old = run(first, "worker", "Earlier worker");
  const current = run(second, "worker", "Current worker");
  const sibling = run(second, "sibling", "Sibling worker");
  expect(applySessionSnapshot(sessionId, { messages: [opener(1, first), opener(2, second)], next_message_seq: 3,
    dispatch_state: { generation: "projection", revision: 0, paused: false, active_request_id: null,
      active_operation: null, items: [] }, active_attempt: null, subagents: [old, current, sibling] })).not.toBeNull();
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  const [earlier, latest] = view.getAllByRole("button", { name: "subagent:spawn_agent" });
  expect(view.getByRole("button", { name: /Earlier worker/ }).closest(".msg-row")).toBe(earlier.closest(".msg-row"));
  for (const name of [/Current worker/, /Sibling worker/]) {
    expect(view.getByRole("button", { name }).closest(".msg-row")).toBe(latest.closest(".msg-row"));
  }
  act(() => handleWsMessage({ type: "subagent", session_id: sessionId, ...old, status: "completed", summary: "Earlier result" }));
  expect(view.container.querySelectorAll(".subagent-card")).toHaveLength(3);
  expect(view.getByText("Earlier result").closest(".msg-row")).toBe(earlier.closest(".msg-row"));
  expect(view.getByRole("button", { name: /Current worker/ }).closest(".subagent-card")).toHaveClass("subagent-running");
  expect(view.getByRole("button", { name: /Sibling worker/ }).closest(".subagent-card")).toHaveClass("subagent-running");
});

it("links a fast child in place and keeps its direct terminal across stale snapshots and history pages", () => {
  const sessionId = "foreground";
  const scope = { request_id: "request", attempt_id: "attempt" };
  const root = { ...scope, tool_call_id: "spawn-call", native: { thread_id: "root", turn_id: "root-turn",
    item_id: "spawn", root_thread_id: "root", root_turn_id: "root-turn" } };
  const child = { ...scope, native: { ...root.native, thread_id: "child", turn_id: "child-turn", item_id: null } };
  const card = { type: "subagent", session_id: sessionId, task_id: "child", name: "Fast helper",
    card_id: JSON.stringify(["request", "attempt", "child", "child-turn"]),
    native_thread_id: "child", native_turn_id: "child-turn", runtime_metadata: child };
  handleWsMessage({ ...card, seq: 1, status: "running" });
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  const button = view.getByRole("button", { name: /Fast helper/ });
  fireEvent.click(button);
  const linked = { ...card, tool_call_id: root.tool_call_id, parent_thread_id: "root",
    runtime_metadata: { ...child, tool_call_id: root.tool_call_id, native: { ...child.native, parent_thread_id: "root" } } };
  // A session read can see the settlement and then a newer cache before
  // the corresponding card patch enters this transcript window.
  act(() => {
    handleWsMessage({ ...browserSamples.app_server_spawn_result.event, session_id: sessionId, seq: 2, runtime_metadata: root });
    useSessionStore.getState().setSubagents(sessionId, [{ ...linked, status: "completed",
      prompt: "", summary: "", description: "", steps: [] }]);
  });
  expect(view.getByText("Parent call: returned · Child work: completed")).toBeVisible();
  act(() => handleWsMessage({ ...linked, seq: 3, status: "completed" }));
  const before = useSessionStore.getState().subagents[sessionId];
  expect(Object.values(before)).toHaveLength(1);
  expect(view.getByText("Parent call: returned · Child work: completed")).toBeVisible();
  act(() => {
    handleWsMessage({ ...linked, seq: 4, status: "failed" });
    useSessionStore.getState().setSubagents(sessionId, Object.values(before), before);
  });
  const check = () => {
    expect(view.container.querySelectorAll(".subagent-card")).toHaveLength(1);
    expect(view.getByRole("button", { name: /Fast helper/ })).toBe(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(view.getByText("Parent call: returned · Child work: failed")).toBeVisible();
  };
  check();
  const store = useSessionStore.getState();
  expect(Object.values(store.subagents[sessionId])[0].status).toBe("failed");
  const saved = store.messages[sessionId].filter((row) => row.seq! > 0);
  act(() => {
    store.setSubagents(sessionId, []);
    applyTranscript(sessionId, { messages: saved.slice(1), oldest_loaded_seq: 2, next_message_seq: 5, has_more_messages: true });
  });
  check();
  act(() => store.prependMessages(sessionId, saved.slice(0, 1), 1, false, {
    beforeSeq: 2, window: useSessionStore.getState().messageWindows[sessionId] }));
  check();
  const rows = useSessionStore.getState().messages[sessionId];
  expect(nativeOutput.nativeDetailAnchor(rows, nativeOutput.nativeCardState(rows, card.card_id)!)).toBe(1);
});

it.each(["canonical call", "legacy spawn card"])("keeps an expanded App Server card open through turn binding and refresh (%s)", (mode) => {
  const sessionId = "foreground";
  const call = mode === "canonical call" ? "spawn-call" : null;
  const scope = { request_id: "request", attempt_id: "attempt", tool_call_id: call };
  const root = { ...scope, native: { thread_id: "root", turn_id: "root-turn", item_id: "spawn",
    root_thread_id: "root", root_turn_id: "root-turn" } };
  const child = { ...scope, native: { ...root.native, thread_id: "child", turn_id: "child-turn",
    parent_thread_id: "root", item_id: null } };
  const card = { task_id: "child", card_id: call ? "original-work" :
    JSON.stringify(["request", "attempt", "child", "root", "root-turn", "spawn"]), tool_call_id: call,
    native_thread_id: "child", parent_thread_id: "root", name: "App Server helper",
    description: "", prompt: "", summary: "", steps: [] };
  const tool: Message = { role: "assistant", type: "tool_use", seq: 1, tool_name: "spawnAgent",
    runtime_metadata: root };
  applyTranscript(sessionId, { messages: [tool], oldest_loaded_seq: 1, next_message_seq: 2 });
  const settlement = browserSamples.app_server_spawn_result;
  handleWsMessage({ ...settlement.event, session_id: sessionId, seq: 2, runtime_metadata: root });
  handleWsMessage({ type: "subagent", session_id: sessionId, seq: 3, ...card, native_turn_id: null,
    status: "running", runtime_metadata: root });
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  const button = view.getByRole("button", { name: /App Server helper/ });
  fireEvent.click(button);
  act(() => {
    handleWsMessage({ type: "subagent", session_id: sessionId, seq: 4, ...card, native_turn_id: "child-turn",
      status: "running", runtime_metadata: child });
    handleWsMessage({ type: "assistant_text", session_id: sessionId, seq: 5, content: "Collected child answer",
      runtime_metadata: { ...child, tool_call_id: null, native: { ...child.native, item_id: "answer" } } });
    handleWsMessage({ type: "subagent", session_id: sessionId, seq: 6, ...card, native_turn_id: "child-turn",
      status: "completed", runtime_metadata: child });
  });
  const checkCard = () => {
    expect(view.container.querySelectorAll(".subagent-card")).toHaveLength(1);
    expect(view.getByRole("button", { name: /App Server helper/ })).toBe(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(view.getByText("Collected child answer")).toBeVisible();
    if (call) expect(view.getByText("Parent call: returned · Child work: completed")).toBeVisible();
  };
  checkCard();
  const store = useSessionStore.getState();
  expect(Object.values(store.subagents[sessionId])).toHaveLength(1);
  const reading = view.getByText("Collected child answer").firstChild!;
  const selection = document.getSelection()!;
  selection.setBaseAndExtent(reading, 0, reading, 9);
  try {
    const live = store.messages[sessionId];
    expect(live.find((row) => row.type === "tool_result")?.tool_name).toBeUndefined();
    const saved = live.map((row) => row.type === "tool_result" ? { ...row, ...settlement.message } : row);
    act(() => {
      expect(applySessionSnapshot(sessionId, { messages: saved, oldest_loaded_seq: 1, next_message_seq: 7,
        dispatch_state: { generation: "projection", revision: 0, paused: false, active_request_id: null,
          active_operation: null, items: [] }, active_attempt: null, subagents: [] })).not.toBeNull();
    });
    checkCard();
    expect(view.getByRole("button", { name: /^spawnAgent/ })).toBeVisible();
    expect(view.getByRole("button", { name: /^Result/ })).toBeVisible();
    expect(selection.anchorNode).toBe(reading);
    expect(selection.toString()).toBe("Collected");
  } finally {
    selection.removeAllRanges();
  }
});

it.each(["opener", "result and cards", "result and cards without a snapshot", "result and cards while reading saved details"])(
  "keeps the App Server card and reading selection when older %s enter", async (page) => {
  const sessionId = "foreground";
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "spawn-call",
    native: { thread_id: "root", turn_id: "root-turn", item_id: "spawn", root_thread_id: "root", root_turn_id: "root-turn" } };
  const item = { type: "collabAgentToolCall", tool: "spawnAgent", id: "spawn", senderThreadId: "root",
    receiverThreadIds: ["child"], agentsStates: {}, status: "completed" };
  const opening: Message = { role: "assistant", type: "tool_use", seq: 1, tool_name: "spawnAgent", tool_use_id: "spawn",
    runtime_metadata, tool_input: { threadId: "root", turnId: "root-turn", item: { ...item, status: "inProgress" } } };
  const result: Message = { role: "tool", type: "tool_result", seq: 2, tool_name: "spawnAgent", tool_use_id: "spawn",
    runtime_metadata, content: JSON.stringify({ threadId: "root", turnId: "root-turn", item }) };
  const child = { ...runtime_metadata, native: { ...runtime_metadata.native, thread_id: "child", turn_id: "child-turn",
    parent_thread_id: "root", item_id: null } };
  const run: SubagentRun = { task_id: "child", card_id: JSON.stringify(["request", "attempt", "child", "root", "root-turn", "spawn"]),
    tool_call_id: "spawn-call", name: "Paged helper", native_thread_id: "child", parent_thread_id: "root",
    native_turn_id: "child-turn", status: "running", description: "", prompt: "", summary: "", steps: [], runtime_metadata: child };
  const { runtime_metadata: boundMetadata, ...fields } = run;
  const card: Message = { role: "system", type: "native_subagent", seq: 3, runtime_metadata,
    tool_input: { ...fields, native_turn_id: null } };
  const bound: Message = { ...card, seq: 4, runtime_metadata: boundMetadata, tool_input: fields };
  const answer: Message = { role: "assistant", type: "text", seq: 5, content: "Selected child answer",
    runtime_metadata: { ...child, tool_call_id: null, native: { ...child.native, item_id: "answer" } } };
  const readingDetails = page === "result and cards while reading saved details";
  if (readingDetails) useSessionStore.setState({ token: "detail-reader" });
  const resultInitiallyVisible = page === "opener";
  const window = resultInitiallyVisible ? [result, card, bound, answer] : [answer];
  const earlier = resultInitiallyVisible ? [opening] : [opening, result, card, bound];
  const oldest = window[0].seq!;
  applyTranscript(sessionId, { messages: window, oldest_loaded_seq: oldest,
    next_message_seq: 6, has_more_messages: true });
  const hasSnapshot = page === "result and cards";
  if (hasSnapshot) useSessionStore.getState().setSubagents(sessionId, [run]);
  const fetchDetails = vi.fn(async (input: RequestInfo | URL) => {
    const path = new URL(String(input), document.baseURI).pathname;
    if (!path.includes("/native-details/")) return Response.json({ items: [], next_cursor: null });
    const anchor_seq = Number(path.split("/").at(-1));
    return Response.json({ anchor_seq, child: run, availability: "available",
      messages: [{ ...answer, seq: 6, content: "Selected saved detail" }], next_after_seq: 6, has_more: false });
  });
  if (readingDetails) vi.stubGlobal("fetch", fetchDetails);
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  const helper = view.getByRole("button", { name: resultInitiallyVisible || hasSnapshot ? /Paged helper/ : /agent child/ });
  fireEvent.click(helper);
  const content = readingDetails ? "Selected saved detail" : "Selected child answer";
  const reading = (await view.findByText(content)).firstChild!;
  const selection = document.getSelection()!;
  selection.setBaseAndExtent(reading, 0, reading, 8);
  try {
    act(() => {
      const store = useSessionStore.getState();
      const basis = { window: store.messageWindows[sessionId], beforeSeq: oldest };
      expect(store.prependMessages(sessionId, earlier, 1, false, basis)).toEqual({ state: "merged", added: earlier.length });
    });
    expect(view.container.querySelectorAll(".subagent-card")).toHaveLength(1);
    expect(view.getByRole("button", { name: /Paged helper/ })).toBe(helper);
    expect(helper).toHaveAttribute("aria-expanded", "true");
    expect(selection.anchorNode).toBe(reading);
    expect(selection.toString()).toBe("Selected");
    expect(view.getByRole("button", { name: /^Result.*spawnAgent/ })).toBeVisible();
    expect(view.getByRole("button", { name: /^spawnAgent/ })).toBeVisible();
    expect(view.getByText("Parent call: returned · Child work: running")).toBeVisible();
    if (readingDetails) {
      expect(view.getByText(content).firstChild).toBe(reading);
      const reads = fetchDetails.mock.calls.map(([url]) => String(url)).filter((url) => url.includes("/native-details/"));
      expect(reads).toEqual([expect.stringContaining("/native-details/5?")]);
    }
  } finally {
    selection.removeAllRanges();
  }
});

it("keeps the mounted App Server card when a snapshot drops and restores its cached observation", () => {
  const sessionId = "foreground";
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "spawn-call",
    native: { thread_id: "child", turn_id: "child-turn", root_thread_id: "root", root_turn_id: "root-turn",
      parent_thread_id: "root" } };
  const answer: Message = { role: "assistant", type: "text", seq: 5, content: "Selected child answer",
    runtime_metadata: { ...runtime_metadata, tool_call_id: null, native: { ...runtime_metadata.native, item_id: "answer" } } };
  const run: SubagentRun = { task_id: "child", card_id: "spawn-work", tool_call_id: "spawn-call",
    native_thread_id: "child", native_turn_id: "child-turn", parent_thread_id: "root", status: "running",
    name: "Cached helper", description: "", prompt: "", summary: "", steps: [], runtime_metadata };
  const snapshot = (subagents: SubagentRun[], revision: number) => {
    expect(applySessionSnapshot(sessionId, { messages: [answer], oldest_loaded_seq: 5, next_message_seq: 6,
      dispatch_state: { generation: "projection", revision, paused: false, active_request_id: null,
        active_operation: null, items: [] }, active_attempt: null, subagents })).not.toBeNull();
  };
  snapshot([run], 1);
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  const helper = view.getByRole("button", { name: /Cached helper/ });
  const mount = helper.closest<HTMLElement>("[data-message-key]")?.dataset.messageKey;
  const messageWindow = useSessionStore.getState().messageWindows[sessionId];
  fireEvent.click(helper);
  const reading = view.getByText("Selected child answer").firstChild!;
  const selection = document.getSelection()!;
  selection.setBaseAndExtent(reading, 0, reading, 8);
  try {
    act(() => snapshot([], 2));
    expect(view.container.querySelectorAll(".subagent-card")).toHaveLength(1);
    expect(useSessionStore.getState().messageWindows[sessionId]).toBe(messageWindow);
    const observed = view.getByRole("button", { name: /agent child.*unconfirmed/ });
    expect(observed.closest<HTMLElement>("[data-message-key]")?.dataset.messageKey).toBe(mount);
    expect(observed).toBe(helper);
    expect(helper).toHaveAttribute("aria-expanded", "true");
    expect(selection.anchorNode).toBe(reading);
    expect(selection.toString()).toBe("Selected");
    act(() => snapshot([{ ...run, status: "completed" }], 3));
    expect(view.getByRole("button", { name: /Cached helper.*finished/ })).toBe(helper);
    expect(helper).toHaveAttribute("aria-expanded", "true");
    expect(selection.toString()).toBe("Selected");
  } finally {
    selection.removeAllRanges();
  }
});

it.each([true, false])("shows a failed App Server parent call alongside unconfirmed child work (opening: %s)", (hasOpening) => {
  const sessionId = "foreground";
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "failed-spawn",
    native: { thread_id: "root", turn_id: "root-turn", item_id: "spawn", root_thread_id: "root", root_turn_id: "root-turn" } };
  const tool: Message = { role: "assistant", type: "tool_use", seq: 1, tool_name: "spawnAgent", runtime_metadata };
  const result: Message = { role: "tool", type: "tool_result", seq: 2, tool_name: "spawnAgent", runtime_metadata,
    content: "Spawn reported failure", is_error: true };
  const card: Message = { role: "system", type: "native_subagent", seq: 3, runtime_metadata,
    tool_input: { task_id: "child", card_id: "failed-work", tool_call_id: "failed-spawn", name: "Unconfirmed helper",
      native_thread_id: "child", parent_thread_id: "root", native_turn_id: null, status: "unknown" } };
  useSessionStore.getState().setMessages(sessionId, [...(hasOpening ? [tool] : []), result, card]);
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  expect(view.container.querySelectorAll(".subagent-card")).toHaveLength(1);
  expect(view.getByText("Parent call: failed · Child work: unconfirmed")).toBeVisible();
  expect(view.getByText(/Spawn reported failure/)).toBeVisible();
});

it("does no extra foreground projection for background work or unchanged active request identity", () => {
  // This probe counts the promised work; assertions below also verify the real
  // projection and Footer still respond to their own session's inputs.
  const project = vi.spyOn(nativeOutput, "nativeChatMessages");
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  expect(view.getByText("Saved foreground answer")).toBeVisible();
  const dispatch = (id: string, revision: number, request: string | null = null) => {
    useSessionStore.getState().applyDispatchState(id, { generation: "projection-service", revision,
      active_request_id: request, active_operation: request ? "message" : null, paused: false, items: [] });
  };
  act(() => dispatch("foreground", 1, "current-request"));
  project.mockClear();
  for (let revision = 1; revision <= 20; revision++) {
    act(() => dispatch("background", revision, "other-request"));
    act(() => useSessionStore.getState().upsertSubagent("background", {
      task_id: "other-task", tool_call_id: "other-child", name: "Background helper", prompt: "Work",
      summary: "", steps: [], status: "running", description: `Step ${revision}`,
    }));
    act(() => dispatch("foreground", revision + 1, "current-request"));
  }
  expect(project).not.toHaveBeenCalled();
  act(() => useSessionStore.getState().addMessage("foreground", {
    role: "assistant", type: "text", content: "New foreground answer", seq: 1,
  }));
  expect(project).toHaveBeenCalledTimes(1);
  expect(view.getByText("New foreground answer")).toBeVisible();
  project.mockClear();
  const store = useSessionStore.getState();
  const identity = { request_id: "current-request", attempt_id: "attempt" };
  act(() => store.setActiveAttempt("foreground", identity));
  act(() => store.appendStreamingText("background", "Hidden background delta"));
  expect(view.queryByText("Hidden background delta")).toBeNull();
  act(() => store.appendStreamingText("foreground", "Visible foreground delta", identity));
  expect(view.getByTestId("streaming-text")).toHaveTextContent("Visible foreground delta");
  expect(project).not.toHaveBeenCalled();

  // A child can stream before its card is projected. While reading, those
  // deltas leave the saved window and root output untouched.
  const metadata = { ...identity, native: { thread_id: "child", turn_id: "turn", item_id: "item",
    root_thread_id: "root", root_turn_id: "root-turn" } };
  act(() => store.appendStreamingText("foreground", "Unobserved helper", metadata));
  act(() => store.appendStreamingText("foreground", " keeps streaming", metadata));
  expect(view.queryByText(/Unobserved helper/)).not.toBeInTheDocument();
  expect(view.getByTestId("streaming-text")).toHaveTextContent("Visible foreground delta");
  expect(project).not.toHaveBeenCalled();

  act(() => dispatch("foreground", 22, "next-request"));
  expect(project).toHaveBeenCalledTimes(1);
});
