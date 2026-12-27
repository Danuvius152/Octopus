import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, expect, test } from "vitest";
import { MessageBubble } from "./MessageBubble";
import { nativeChatMessages } from "../lib/nativeOutput";
import { handleWsMessage } from "../hooks/useWebSocket";
import { useSessionStore } from "../stores/sessionStore";

beforeEach(() => useSessionStore.setState({ messages: {}, streamingItems: {}, subagents: {} }));

test.each([
  ["spawnAgent", "Create assistant"], ["sendInput", "Send input"], ["sendMessage", "Send message"],
  ["wait", "Wait for assistants"], ["resumeAgent", "Resume assistant"], ["closeAgent", "Close assistant"],
  ["listAgents", "List assistants"], ["followupTask", "Continue task"], ["interruptAgent", "Interrupt assistant"],
])("shows the action and retains the native %s record", (tool, label) => {
  const runtime_metadata = { request_id: "r", attempt_id: "a", native: {
    thread_id: "root", turn_id: "t", root_thread_id: "root", root_turn_id: "t", item_id: "action",
  } };
  const item = { type: "collabAgentToolCall", tool, id: "action", status: "inProgress",
    senderThreadId: "root", receiverThreadIds: ["helper"], agentsStates: {} };
  render(<MessageBubble sessionId="s" message={{ role: "assistant", type: "tool_use", tool_name: tool,
    runtime_metadata, tool_input: { threadId: "root", turnId: "t", item } }} />);
  const toggle = screen.getByRole("button");
  expect(toggle).toHaveTextContent(label);
  expect(toggle).toHaveTextContent(tool);
  fireEvent.click(toggle);
  expect(screen.getByText(/receiverThreadIds/)).toHaveTextContent("helper");
});

test.each([["wait_agent", "Wait for assistants"], ["resume_agent", "Resume assistant"], ["close_agent", "Close assistant"]])(
  "keeps the exec %s action on live and saved receipts", (tool, label) => {
    const sessionId = `exec-${tool}`;
    handleWsMessage({ type: "tool_result", tool: `subagent:${tool}`, session_id: sessionId,
      tool_use_id: "item_1", seq: 1, output: "./notes.txt", is_error: false });
    const [live] = useSessionStore.getState().messages[sessionId];
    const view = render(<MessageBubble sessionId={sessionId} message={live} />);
    expect(screen.getByRole("button")).toHaveTextContent(`${label} · Returned`);
    view.rerender(<MessageBubble sessionId={sessionId} message={{ type: "tool_result", role: "tool",
      tool_name: `subagent:${tool}`, tool_use_id: "item_1", seq: 1, content: "./notes.txt" }} />);
    expect(screen.getByRole("button")).toHaveTextContent(`${label} · Returned`);
  });

test("names a wait receipt without calling it the helper result", () => {
  const runtime_metadata = { request_id: "r", attempt_id: "a", native: {
    thread_id: "root", turn_id: "t", root_thread_id: "root", root_turn_id: "t", item_id: "action",
  } };
  render(<MessageBubble sessionId="s" message={{ role: "tool", type: "tool_result", tool_name: "wait",
    runtime_metadata, content: "wait receipt", tool_input: {
      native_item: { id: "action", type: "collabAgentToolCall", tool: "wait", status: "completed" },
    } }} />);
  expect(screen.getByRole("button")).toHaveTextContent("Wait for assistants · Returned");
});

test.each([true, false])("refreshed helper completion distinguishes a confirmed final from observed output (final=%s)", final => {
  const observed = { request_id: "r", attempt_id: "a", native: {
    thread_id: "child", turn_id: "t", root_thread_id: "root", root_turn_id: "rt",
  } };
  useSessionStore.getState().setMessages("s", [
    { role: "system", type: "native_subagent", seq: 1, runtime_metadata: observed,
      tool_input: { task_id: "child", card_id: "c", name: "/root/reviewer", status: "running", native_thread_id: "child", native_turn_id: "t" } },
    { role: "assistant", type: "text", seq: 2, content: "Helper result",
      runtime_metadata: { ...observed, native: { ...observed.native, item_id: "answer", ...(final && { phase: "final_answer" }) } } },
    { role: "system", type: "native_subagent", seq: 3, runtime_metadata: observed,
      tool_input: { task_id: "child", card_id: "c", status: "completed", native_thread_id: "child", native_turn_id: "t" } },
    { role: "assistant", type: "text", seq: 4, content: "Root result" },
  ]);
  const messages = nativeChatMessages(useSessionStore.getState().messages.s);
  const { container } = render(<>{messages.map((message) => <MessageBubble key={message.seq} message={message} sessionId="s" />)}</>);
  expect(container.querySelectorAll(".subagent-card")).toHaveLength(1);
  expect(screen.getByText(final ? "Completed" : "Completed · No confirmed answer yet")).toBeVisible();
  expect(screen.getByText("Root result")).toBeInTheDocument();
  expect(screen.queryAllByText("Helper result")).toHaveLength(final ? 1 : 0);
  fireEvent.click(screen.getByRole("button", { name: /reviewer/ }));
  expect(screen.getByText(final ? "Result" : "Observed output")).toBeVisible();
  expect(screen.getByText("Helper result")).toBeVisible();
});

test("the existing snapshot supplies an active card when the loaded window has only tool output", () => {
  useSessionStore.getState().setSubagents("s", [{
    task_id: "child", card_id: "cached", native_thread_id: "child", native_turn_id: "t", status: "running",
    name: "/root/cached", description: "working", prompt: "", summary: "", steps: [],
    runtime_metadata: { request_id: "r", attempt_id: "a", native: {
      thread_id: "child", turn_id: "t", item_id: null, root_thread_id: "root", root_turn_id: "rt" } },
  }]);
  const store = useSessionStore.getState();
  const rows = nativeChatMessages([{ role: "tool", type: "tool_result", seq: 12, content: "Saved tool output" }],
    Object.values(store.subagents.s));
  render(<>{rows.map((row) => <MessageBubble key={row.seq ?? "snapshot"} sessionId="s" message={row} />)}</>);
  expect(screen.getByText("cached")).toBeVisible();
  expect(screen.queryByText("/root/cached")).toBeNull();
  expect(screen.getByText("working")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: /cached.*Running/ }));
  expect(screen.getByText("Agent path")).toBeVisible();
  expect(screen.getByText("/root/cached")).toBeVisible();
  expect(screen.queryByText("Original task")).toBeNull();
  expect(screen.getByText("Running")).toBeVisible();
});
