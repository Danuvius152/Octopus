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

it("keeps the original Claude layout for a saved helper without its parent in the window", () => {
  const saved: Message = { role: "system", type: "native_subagent", seq: 3,
    runtime_metadata: { request_id: "r", attempt_id: "a", tool_call_id: "call" },
    tool_input: { task_id: "task", card_id: "card", tool_call_id: "call", name: "Explore",
      status: "completed", description: "Reading files", prompt: "Check the notes", summary: "Found it",
      steps: ["Opened notes"], tokens: 0, tool_uses: 0, duration_ms: 0 } };
  useSessionStore.setState(state => ({ sessions: state.sessions.map(s => ({ ...s, backend: "claude-code" })) }));
  applyTranscript("foreground", { messages: [saved], oldest_loaded_seq: 3, next_message_seq: 4, has_more_messages: true });
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  const toggle = view.getByRole("button", { name: /Explore/ });
  expect(toggle).toHaveAccessibleName(/^Explore\s*done$/);
  expect(view.getByText("Found it")).toBeVisible();
  fireEvent.click(toggle);
  expect(view.container.querySelector(".subagent-detail")?.textContent).toMatch(/answer.*Found it.*Opened notes.*brief.*Check the notes/);
});

it.each([
  { expanded: true, adjacent: false, preview: false },
  { expanded: false, adjacent: false, preview: false },
  { expanded: true, adjacent: true, preview: false },
  { expanded: true, adjacent: false, preview: true },
])("keeps an unnamed receipt's reading state when the original call arrives ($expanded, $adjacent, $preview)", async ({ expanded, adjacent, preview }) => {
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "call" };
  const receipt: Message = { role: "tool", type: "tool_result", seq: 3, content: "Earlier wait returned", runtime_metadata };
  const call: Message = { role: "assistant", type: "tool_use", seq: 2, tool_name: "subagent:wait_agent", runtime_metadata };
  const other = { ...runtime_metadata, tool_call_id: "other" };
  const full = { ...receipt, content: "Earlier wait returned in full" };
  const reads = vi.fn(() => Response.json(full));
  if (preview) {
    useSessionStore.setState({ token: "receipt-reader" });
    receipt.body_state = "preview";
    receipt.detail_ref = "/api/sessions/foreground/messages/3";
    vi.stubGlobal("fetch", async (input: RequestInfo | URL) =>
      new URL(String(input), document.baseURI).pathname === receipt.detail_ref
        ? reads() : Response.json({ items: [], next_cursor: null }));
  }
  const messages = adjacent ? [{ ...receipt, seq: 2, content: "Other receipt", runtime_metadata: other }, receipt] : [receipt];
  const earlier = adjacent ? [{ ...call, seq: 0, runtime_metadata: other }, { ...call, seq: 1 }] : [call];
  applyTranscript("foreground", { messages, oldest_loaded_seq: messages[0].seq!, next_message_seq: 4, has_more_messages: true });
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  const result = view.getByRole("button", { name: /Result.*Earlier wait returned/ });
  expect(reads).not.toHaveBeenCalled();
  fireEvent.click(result);
  const text = preview ? "Earlier wait returned in full" : "Earlier wait returned";
  const selected = (await view.findByText(text)).firstChild!;
  if (expanded) document.getSelection()!.setBaseAndExtent(selected, 0, selected, 7);
  else fireEvent.click(result);
  act(() => {
    const store = useSessionStore.getState();
    expect(store.prependMessages("foreground", earlier, earlier[0].seq!, false,
      { window: store.messageWindows.foreground, beforeSeq: messages[0].seq! }).state).toBe("merged");
  });
  expect(view.getByRole("button", { name: /Assistant activity/, expanded })).toBeVisible();
  if (expanded) {
    expect(result).toHaveAccessibleName(/Wait for assistants · Returned/);
    expect(view.getByText(text).firstChild).toBe(selected);
    expect(document.getSelection()?.toString()).toBe("Earlier");
    if (preview) expect(reads).toHaveBeenCalledTimes(1);
  } else {
    expect(view.queryByText("Earlier wait returned")).toBeNull();
  }
});

it("preserves the selected helper between two receipts as their calls enter the window", () => {
  const receipt = (seq: number): Message => ({ role: "tool", type: "tool_result", seq, content: `Receipt ${seq}`,
    runtime_metadata: { request_id: "r", attempt_id: "a", tool_call_id: `call-${seq}` } });
  const opening = (seq: number, result: number): Message => ({ role: "assistant", type: "tool_use", seq,
    tool_name: "subagent:wait_agent", runtime_metadata: receipt(result).runtime_metadata });
  const card: Message = { role: "system", type: "native_subagent", seq: 4,
    runtime_metadata: { request_id: "r", attempt_id: "a", tool_call_id: "child" },
    tool_input: { task_id: "task", card_id: "card", tool_call_id: "child", name: "Explore",
      status: "completed", summary: "Selected answer" } };
  applyTranscript("foreground", { messages: [receipt(3), card, receipt(5)], oldest_loaded_seq: 3,
    next_message_seq: 6, has_more_messages: true });
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  const helper = view.getByRole("button", { name: /Explore/ });
  fireEvent.click(helper);
  const text = view.getByText("Selected answer").firstChild!;
  document.getSelection()!.setBaseAndExtent(text, 0, text, 8);
  const order = () => Array.from(view.container.querySelectorAll<HTMLElement>("[data-message-key]"), el => el.dataset.messageKey);
  const original = order();
  act(() => {
    const store = useSessionStore.getState();
    const earlier = [opening(1, 3), opening(2, 5)];
    expect(store.prependMessages("foreground", earlier, 1, false,
      { window: store.messageWindows.foreground, beforeSeq: 3 }).state).toBe("merged");
  });
  expect(view.getAllByRole("button", { name: /Assistant activity/, expanded: false })).toHaveLength(2);
  expect(order()).toEqual(original);
  expect(helper).toHaveAttribute("aria-expanded", "true");
  expect(view.getByText("Selected answer").firstChild).toBe(text);
  expect(document.getSelection()?.toString()).toBe("Selected");
});

it("keeps the selected result when paging reveals the fileChange opening and its path", () => {
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "change",
    native: { thread_id: "root", turn_id: "turn", root_thread_id: "root", root_turn_id: "turn", item_id: "edit" } };
  const call: Message = { role: "assistant", type: "tool_use", seq: 1, tool_name: "fileChange", runtime_metadata,
    tool_input: { threadId: "root", turnId: "turn", item: { id: "edit", type: "fileChange", status: "inProgress",
      changes: [{ path: "readme.md", kind: { type: "add" }, diff: "New content" }] } } };
  const result: Message = { role: "tool", type: "tool_result", seq: 2, tool_name: "fileChange", runtime_metadata,
    content: "Selected result" };
  applyTranscript("foreground", { messages: [result], oldest_loaded_seq: 2, next_message_seq: 3, has_more_messages: true });
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  const button = view.getByRole("button", { name: /Selected result/ });
  fireEvent.click(button);
  const text = view.getByText("Selected result").firstChild!;
  document.getSelection()!.setBaseAndExtent(text, 0, text, 8);
  act(() => {
    const store = useSessionStore.getState();
    expect(store.prependMessages("foreground", [call], 1, false,
      { window: store.messageWindows.foreground, beforeSeq: 2 }).state).toBe("merged");
  });
  expect(button).toBeVisible();
  expect(button).toHaveAttribute("aria-expanded", "true");
  expect(view.getByText("Selected result").firstChild).toBe(text);
  expect(document.getSelection()?.toString()).toBe("Selected");
  expect(view.getByRole("button", { name: /fileChange.*readme.md/ })).toBeVisible();
  expect(view.queryByText(/New content/)).toBeNull();
});

it.each([true, false])("keeps a failed receipt visible and restores the action only on its own full record (same call=%s)", async same => {
  const scope = { request_id: "r", attempt_id: "a", tool_call_id: "call" };
  const call: Message = { role: "assistant", type: "tool_use", seq: 1, tool_name: "subagent:wait_agent", runtime_metadata: scope };
  const receipt: Message = { role: "tool", type: "tool_result", seq: 2, is_error: true, content: "Failure preview",
    runtime_metadata: scope, body_state: "preview", detail_ref: "/api/sessions/foreground/messages/2" };
  const reads = vi.fn(() => Response.json({ role: "tool", type: "tool_result", seq: 2, is_error: true,
    content: "Full failure", runtime_metadata: same ? scope : { ...scope, attempt_id: "other" } }));
  useSessionStore.setState({ token: "reader" });
  vi.stubGlobal("fetch", async (input: RequestInfo | URL) =>
    new URL(String(input), document.baseURI).pathname === receipt.detail_ref
      ? reads() : Response.json({ items: [], next_cursor: null }));
  applyTranscript("foreground", { messages: [call, receipt], oldest_loaded_seq: 1, next_message_seq: 3 });
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  const failure = view.getByRole("button", { name: /Wait for assistants · Failed.*Failure preview/ });
  expect(reads).not.toHaveBeenCalled();
  fireEvent.click(failure);
  if (same) {
    expect(await view.findByText("Full failure")).toBeVisible();
  } else {
    expect(await view.findByRole("alert")).toHaveTextContent("does not match this call");
    expect(view.queryByText("Full failure")).toBeNull();
    expect(view.getByText("Failure preview")).toBeVisible();
  }
  expect(failure).toHaveAccessibleName(/Wait for assistants · Failed/);
  expect(view.getByRole("button", { name: /Assistant activity · 1 record/, expanded: false })).toBeVisible();
  expect(reads).toHaveBeenCalledTimes(1);
});

it("recovers unnamed exec receipts only from their own saved calls and keeps failures visible", () => {
  const call = { request_id: "request", attempt_id: "attempt", tool_call_id: "wait-call" };
  const opening: Message = { role: "assistant", type: "tool_use", seq: 1, tool_name: "subagent:wait_agent",
    tool_use_id: "raw", runtime_metadata: call };
  const result: Message = { role: "tool", type: "tool_result", seq: 2, tool_use_id: "raw",
    content: "Earlier wait returned", runtime_metadata: call };
  const failed = { ...call, tool_call_id: "failed" };
  applyTranscript("foreground", { messages: [opening, result,
    { ...result, seq: 3, content: "Other attempt", runtime_metadata: { ...call, attempt_id: "later" } },
    { ...opening, seq: 4, runtime_metadata: failed },
    { ...result, seq: 5, runtime_metadata: failed, is_error: true, content: "Failed receipt" }],
    oldest_loaded_seq: 1, next_message_seq: 6 });
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  expect(view.queryByText("Earlier wait returned")).toBeNull();
  expect(view.getByRole("button", { name: /Result.*Other attempt/ })).toBeVisible();
  expect(view.getByRole("button", { name: /Wait for assistants · Failed.*Failed receipt/ })).toBeVisible();
  fireEvent.click(view.getByRole("button", { name: /Assistant activity · 2 records/ }));
  expect(view.getByRole("button", { name: /Wait for assistants · Returned.*Earlier wait returned/ })).toBeVisible();
  expect(result.tool_name).toBeUndefined();
});

it("retains the open activity and selected receipt when an earlier action joins the group", () => {
  const receipt = (seq: number): Message => ({ role: "tool", type: "tool_result", seq,
    tool_name: "subagent:wait_agent", content: `Waiting receipt ${seq}`,
    runtime_metadata: { request_id: "r", attempt_id: "a", tool_call_id: `call-${seq}` } });
  applyTranscript("foreground", { messages: [receipt(3)], oldest_loaded_seq: 3,
    next_message_seq: 4, has_more_messages: true });
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  const toggle = view.getByRole("button", { name: /Assistant activity/ });
  fireEvent.click(toggle);
  fireEvent.click(view.getByRole("button", { name: /Wait for assistants/ }));
  const selected = view.getByText("Waiting receipt 3").firstChild!;
  document.getSelection()!.setBaseAndExtent(selected, 0, selected, 7);
  act(() => {
    const store = useSessionStore.getState();
    expect(store.prependMessages("foreground", [receipt(2)], 2, false,
      { window: store.messageWindows.foreground, beforeSeq: 3 }).state).toBe("merged");
  });
  expect(view.getByRole("button", { name: /Assistant activity · 2 records/ })).toBe(toggle);
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  expect(view.getByText("Waiting receipt 3").firstChild).toBe(selected);
  expect(document.getSelection()?.toString()).toBe("Waiting");
});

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
  expect(view.queryByText(/subagent:spawn_agent/)).toBeNull();
  expect(view.getByRole("button", { name: /Native helper/ })).toBeVisible();
  fireEvent.click(view.getByRole("button", { name: /Assistant activity/ }));
  const toolRows = view.getAllByRole("button", { name: "Create assistant · subagent:spawn_agent" });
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
  const card = { task_id: "call", card_id: "call", tool_call_id: "call", name: "AGY helper",
    status: "unknown" as const, description: "Read the notes", acp_type: "research", prompt: "", summary: "", steps: [] };
  const rows: Message[] = [{ role: "system", type: "native_subagent", seq: 2, runtime_metadata: metadata,
    acp_subagent_invocation: true, tool_input: card }];
  const tool: Message = { role: "assistant", type: "tool_use", seq: 1, tool_name: "invoke_subagent",
    tool_input: { Role: "Other role", Prompt: "Unrelated notes" },
    runtime_metadata: { ...metadata, tool_call_id: "call", record: {
      version: 1, source: { kind: "acp", session_id: "root", root_session_id: "root" },
    } } };
  if (mode === "live") {
    handleWsMessage({ type: "tool_use", session_id: sessionId, seq: 1, tool: tool.tool_name, input: tool.tool_input,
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
  const button = view.getByRole("button", { name: /AGY helper.*Read the notes.*Dispatched.*unconfirmed/ });
  expect(view.queryByText(/invoke_subagent/)).toBeNull();
  fireEvent.click(button);
  expect(view.getByText("research")).toBeVisible();
  expect(view.queryByText(/1 steps/)).toBeNull();
  expect(view.getAllByText(/Local transcript supplement is unavailable/)).toHaveLength(1);
  if (mode !== "card-only window") {
    fireEvent.click(view.getByRole("button", { name: /Assistant activity/ }));
    expect(view.getByRole("button", { name: "invoke_subagent" })).toBeVisible();
  }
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
    expect(view.getByText("Dispatch failed · Child unconfirmed")).toBeVisible();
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
  const activity = view.getAllByRole("button", { name: /Assistant activity/ });
  expect(activity).toHaveLength(2);
  activity.forEach(button => fireEvent.click(button));
  const [earlier, latest] = view.getAllByRole("button", { name: "Create assistant · subagent:spawn_agent" });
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

it("keeps Codex paths, tasks and steps separate across WS and a cold transcript", () => {
  const session_id = "foreground";
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "spawn-call",
    native: { thread_id: "child", turn_id: "child-turn", root_thread_id: "root", root_turn_id: "root-turn",
      parent_thread_id: "root" } };
  const card = { task_id: "child", native_thread_id: "child", native_turn_id: "child-turn", parent_thread_id: "root",
    card_id: JSON.stringify(["request", "attempt", "child", "root", "root-turn", "spawn"]),
    tool_call_id: "spawn-call", name: "reviewer", agent_path: "/root/helper", status: "running" };
  const event = { type: "subagent", session_id, runtime_metadata, ...card };
  useSessionStore.getState().setSubagents(session_id, [{ ...card, runtime_metadata, status: "running",
    name: "", agent_path: "/root/stale", status_seq: 0, prompt: "", summary: "", description: "", steps: [] }]);
  handleWsMessage({ ...event, name: "", seq: 1, prompt: "Audit docs", steps: [] });
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  const helper = () => view.getByRole("button", { name: /reviewer/ });
  const initial = view.getByRole("button", { name: /sub-agent.*Audit docs/ });
  fireEvent.click(initial);
  expect(view.getByText("Agent path")).toBeVisible();
  expect(Object.values(useSessionStore.getState().subagents[session_id])).toMatchObject([
    { agent_path: "/root/helper", status_seq: 1 },
  ]);
  expect(view.queryByText("/root/stale")).toBeNull();
  expect(view.getByText("/root/helper")).toBeVisible();
  act(() => { handleWsMessage({ ...event, seq: 2 }); });
  expect(helper()).toHaveTextContent("Audit docs");
  expect(view.getByText("/root/helper")).toBeVisible();
  expect(view.queryAllByRole("listitem")).toHaveLength(0);
  const progress = { ...event, seq: 3, steps: ["Commentary"] };
  act(() => { handleWsMessage(progress); handleWsMessage(progress); });
  expect(view.getAllByRole("listitem")).toHaveLength(1);
  expect(view.getByRole("listitem")).toHaveTextContent("Commentary");
  expect(helper()).toHaveTextContent("Audit docs");
  const saved = useSessionStore.getState().messages[session_id].filter(row => row.type === "native_subagent");
  expect(JSON.stringify(saved)).not.toContain("Audit docs");
  const reload = (messages: Message[]) => act(() => {
    useSessionStore.getState().setSubagents(session_id, []);
    applyTranscript(session_id, { messages, oldest_loaded_seq: messages[0].seq!, next_message_seq: 4, has_more_messages: false });
  });
  reload(saved);
  expect(view.getByText("/root/helper")).toBeVisible();
  expect(helper()).not.toHaveTextContent("Audit docs");
  expect(view.queryByText("Original task")).toBeNull();
  expect(view.getByRole("listitem")).toHaveTextContent("Commentary");
  const opener = (parent: string): Message => ({ role: "assistant", type: "tool_use", tool_name: "spawnAgent", seq: 0,
    runtime_metadata: { ...runtime_metadata, native: { ...runtime_metadata.native, thread_id: parent,
      turn_id: "root-turn", item_id: "spawn" } },
    tool_input: { threadId: parent, turnId: "root-turn", item: { id: "spawn", type: "collabAgentToolCall",
      tool: "spawnAgent", receiverThreadIds: ["child"], senderThreadId: parent, prompt: "Audit docs" } } });
  reload([opener("other"), ...saved]);
  expect(helper()).not.toHaveTextContent("Audit docs");
  reload([opener("root"), ...saved]);
  expect(helper()).toHaveTextContent("Audit docs");
  expect(view.getByRole("listitem")).toHaveTextContent("Commentary");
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
  expect(view.queryByText(/Parent call:|^Turn /)).toBeNull();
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
    fireEvent.click(view.getByRole("button", { name: /Assistant activity/ }));
    expect(view.getByRole("button", { name: /^Create assistant · Returned/ })).toBeVisible();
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
    body_state: "preview", detail_ref: `/api/sessions/${sessionId}/messages/1`, runtime_metadata,
    tool_input: { threadId: "root", turnId: "root-turn", item: { ...item, prompt: "Inspect logs…", status: "inProgress" } } };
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
  const helper = view.getByRole("button", { name: resultInitiallyVisible || hasSnapshot ? /Paged helper/ : /sub-agent/ });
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
    const activity = view.getByRole("button", { name: /Assistant activity/ });
    expect(activity).toHaveAttribute("aria-expanded", "false");
    expect(view.queryByText(/spawnAgent/)).toBeNull();
    fireEvent.click(activity);
    expect(view.getByRole("button", { name: /^Create assistant · Returned.*spawnAgent/ })).toBeVisible();
    expect(view.getByRole("button", { name: /^Create assistant · spawnAgent/ })).toBeVisible();
    expect(helper.closest(".subagent-card")?.querySelector(".subagent-prompt")).toHaveTextContent("Inspect logs…");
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
    const observed = view.getByRole("button", { name: /sub-agent.*unconfirmed/ });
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
