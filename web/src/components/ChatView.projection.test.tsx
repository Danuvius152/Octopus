import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { VirtuosoMockContext } from "react-virtuoso";
import * as nativeOutput from "../lib/nativeOutput";
import { useSessionStore, type Message, type SessionInfo, type SubagentRun } from "../stores/sessionStore";
import { handleWsMessage } from "../hooks/useWebSocket";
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
    messageWindows: {},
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
    name: "Native helper", description: "running probe", status: "running", prompt: "", summary: "", steps: [] };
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

it.each(["snapshot", "off-page snapshot", "live"])("shows the AGY invocation gap once in a %s", (mode) => {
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
  if (mode !== "off-page snapshot") expect(view.getByRole("button", { name: "invoke_subagent" })).toBeVisible();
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
