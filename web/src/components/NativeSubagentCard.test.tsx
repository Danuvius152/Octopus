import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, expect, test } from "vitest";
import { MessageBubble } from "./MessageBubble";
import { nativeChatMessages } from "../lib/nativeOutput";
import { useSessionStore } from "../stores/sessionStore";

beforeEach(() => useSessionStore.setState({ messages: {}, streamingItems: {}, subagents: {} }));

test("collected native helper body appears in its card after refresh with its actual completion", () => {
  const observed = { request_id: "r", attempt_id: "a", native: {
    thread_id: "child", turn_id: "t", root_thread_id: "root", root_turn_id: "rt",
  } };
  useSessionStore.getState().setMessages("s", [
    { role: "system", type: "native_subagent", seq: 1, runtime_metadata: observed,
      tool_input: { task_id: "child", card_id: "c", name: "/root/reviewer", status: "running", native_thread_id: "child", native_turn_id: "t" } },
    { role: "assistant", type: "text", seq: 2, content: "Helper result",
      runtime_metadata: { ...observed, native: { ...observed.native, item_id: "answer" } } },
    { role: "system", type: "native_subagent", seq: 3, runtime_metadata: observed,
      tool_input: { task_id: "child", card_id: "c", status: "completed", native_thread_id: "child", native_turn_id: "t" } },
    { role: "assistant", type: "text", seq: 4, content: "Root result" },
  ]);
  const messages = nativeChatMessages(useSessionStore.getState().messages.s);
  const { container } = render(<>{messages.map((message) => <MessageBubble key={message.seq} message={message} sessionId="s" />)}</>);
  expect(container.querySelectorAll(".subagent-card")).toHaveLength(1);
  expect(screen.getByText("helper finished")).toBeInTheDocument();
  expect(screen.getByText("Root result")).toBeInTheDocument();
  expect(screen.getAllByText("Helper result")).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: /reviewer/ }));
  expect(screen.getByText("Helper result")).toBeInTheDocument();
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
  expect(screen.getByText("/root/cached")).toBeInTheDocument();
  expect(screen.getByText("working")).toBeInTheDocument();
  expect(screen.queryByText("helper finished")).not.toBeInTheDocument();
});
