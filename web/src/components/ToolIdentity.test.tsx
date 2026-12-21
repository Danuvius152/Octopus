import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { MessageBubble } from "./MessageBubble";
import { useSessionStore, type BgTask, type Message, type SubagentRun } from "../stores/sessionStore";
import type { ToolReceipt } from "../api";
import { handleWsMessage } from "../hooks/useWebSocket";
import { applyTranscript } from "../lib/transcript";
import { nativeChatMessages } from "../lib/nativeOutput";
import type { MessageInput } from "../lib/turnOutcome";
import { SessionAuxiliaryNotice } from "./SessionAuxiliaryNotice";

const metadata = (call: string, receipt?: ToolReceipt) => ({
  request_id: `request-${call}`, attempt_id: `attempt-${call}`, tool_call_id: call,
  receipt: receipt ?? null,
});
const task = (id: string, status: BgTask["status"]): BgTask => ({
  id, session_id: "parent", command: "pytest tests/", description: "Run backend tests", status,
  output_preview: status === "completed" ? "All passed" : "", exit_code: status === "completed" ? 0 : null,
  truncated: false, started_at: "2026-10-14T00:00:00Z", completed_at: null,
});
const toolUse = (call: string): Message => ({
  role: "assistant", type: "tool_use", tool_name: "mcp__bg__run", tool_use_id: "item_0",
  tool_input: { command: "pytest tests/" }, runtime_metadata: metadata(call),
});
const result = (call: string, taskId: string): Message => ({
  role: "tool", type: "tool_result", tool_use_id: "item_0", content: `Started background command ${taskId}`,
  runtime_metadata: metadata(call, { kind: "bg", task_id: taskId }),
});

beforeEach(() => {
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "token" }, true);
  vi.stubGlobal("fetch", vi.fn(async () => new Response("[]", { status: 200 })));
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("keeps both sides of a paired preview and rejects the wrong attempt at either full read", async () => {
  const runtime_metadata = metadata("paired");
  const call: Message = { role: "assistant", type: "tool_use", tool_name: "Bash", seq: 1, runtime_metadata,
    body_state: "preview", detail_ref: "/api/sessions/parent/messages/1", tool_input: { command: "short" } };
  const settlement: Message = { role: "tool", type: "tool_result", seq: 2, runtime_metadata,
    body_state: "preview", detail_ref: "/api/sessions/parent/messages/2", content: "short output" };
  const input = { ...call, body_state: "inline", tool_input: { command: "original command" } };
  const output = { ...settlement, body_state: "inline", content: "original output" };
  const other = { ...runtime_metadata, attempt_id: "different" };
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(Response.json({ ...input, runtime_metadata: other }))
    .mockResolvedValueOnce(Response.json(input))
    .mockResolvedValueOnce(Response.json({ ...output, runtime_metadata: other }))
    .mockResolvedValueOnce(Response.json(output)));
  const [row] = nativeChatMessages([call, settlement]);
  render(<MessageBubble sessionId="parent" message={row} />);
  for (const name of [/Bash/, /Result/]) {
    fireEvent.click(screen.getByRole("button", { name }));
    expect(await screen.findByRole("alert")).toHaveTextContent("does not match");
    fireEvent.click(screen.getByRole("button", { name: "Retry full message" }));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  }
  expect(await screen.findByText("original output")).toBeVisible();
  expect(screen.getByText("original command", { selector: "pre" })).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(4);
});

it.each(["live", "history"])("binds identical bg commands and repeated provider IDs correctly in %s order", async (mode) => {
  const old = toolUse("call-old");
  const fresh = toolUse("call-new");
  if (mode === "live") {
    for (const [call, id, seq] of [["call-old", "bg-old", 1], ["call-new", "bg-new", 3]] as const) {
      handleWsMessage({ type: "tool_use", session_id: "parent", seq: seq - 1,
        tool: "mcp__bg__run", input: { command: "pytest tests/" }, tool_use_id: "item_0", runtime_metadata: metadata(call) });
      handleWsMessage({ type: "tool_result", session_id: "parent", seq, output: `Started ${id}`,
        tool_use_id: "item_0", runtime_metadata: metadata(call, { kind: "bg", task_id: id }) });
    }
    useSessionStore.getState().setBgTasks("parent", [task("bg-old", "completed"), task("bg-new", "running")]);
  } else {
    useSessionStore.getState().setMessages("parent", [old, result("call-old", "bg-old"), fresh, result("call-new", "bg-new")]);
    useSessionStore.getState().setBgTasks("parent", [task("bg-new", "running"), task("bg-old", "completed")]);
  }
  const { container } = render(<><MessageBubble sessionId="parent" message={old} /><MessageBubble sessionId="parent" message={fresh} /></>);
  const cards = container.querySelectorAll<HTMLElement>(".octo-bgtask-chip");
  expect(within(cards[0]).getByText("bg · completed")).toBeTruthy();
  expect(within(cards[0]).queryByTitle("Cancel this background task")).toBeNull();
  expect(within(cards[1]).getByText("bg · running")).toBeTruthy();
  await act(async () => fireEvent.click(within(cards[1]).getByTitle("Cancel this background task")));
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/bg-tasks/bg-new/cancel"), expect.objectContaining({ method: "POST" }));
  expect(screen.getAllByText("pytest tests/")).toHaveLength(2);
});

it("shows an exact-call failure without borrowing an identically named task", () => {
  const failed = { ...result("call-failed", "bg-live"), is_error: true, content: "Command rejected" };
  useSessionStore.getState().setMessages("parent", [toolUse("call-failed"), failed]);
  useSessionStore.getState().setBgTasks("parent", [task("bg-live", "running")]);
  render(<MessageBubble sessionId="parent" message={toolUse("call-failed")} />);
  expect(screen.getByText("Background command failed to start")).toBeTruthy();
  expect(screen.queryByTitle("Cancel this background task")).toBeNull();
});

it("keeps a newly emitted bg call pending until its own receipt arrives", () => {
  useSessionStore.getState().setBgTasks("parent", [task("unrelated", "running")]);
  render(<MessageBubble sessionId="parent" message={toolUse("call-pending")} />);
  expect(screen.getByText("Waiting for background task receipt…")).toBeTruthy();
  expect(screen.queryByTitle("Cancel this background task")).toBeNull();
});

it.each([false, true])("uses the cold-window settlement for the background card and auxiliary notice (reference=%s)", (reference) => {
  const record = { version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" } };
  const call = { ...toolUse("cold"), seq: 1, runtime_metadata: { ...metadata("cold"), record } };
  const saved = { ...result("cold", "actual"), seq: 2, runtime_metadata: { ...metadata("cold", { kind: "bg", task_id: "actual" }), record } };
  applyTranscript("parent", { oldest_loaded_seq: 3, next_message_seq: 4, has_more_messages: true, messages: [
    { role: "tool", type: "tool_patch", seq: 3, runtime_metadata: call.runtime_metadata,
      content: { mode: "update", name: "Run tests", raw_output: false }, tool_context: reference ? [call] : [call, saved],
      ...(reference && { tool_context_refs: [{ seq: 2, type: "tool_result", receipt: saved.runtime_metadata.receipt,
        detail_ref: "/api/sessions/parent/messages/2" }] }) },
  ] });
  useSessionStore.getState().setBgTasks("parent", [task("actual", "running")]);
  useSessionStore.getState().setAuxiliaryTaskFailure("parent", "actual", "Could not read summary");
  const [view] = nativeChatMessages(useSessionStore.getState().messages.parent);
  render(<><MessageBubble sessionId="parent" message={view} /><SessionAuxiliaryNotice sessionId="parent" /></>);
  expect(screen.getByTitle("Cancel this background task")).toBeVisible();
  expect(screen.getByRole("button", { name: /Run tests/ })).toBeVisible();
  expect(screen.queryByText(/Waiting for background task receipt/)).toBeNull();
  expect(screen.queryByText("Could not refresh background task details.")).toBeNull();
});

it.each(["history prepend", "later reference", "deferred reference"])("merges a saved settlement body and receipt through %s", (transition) => {
  const record = { version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" } };
  const runtime_metadata = { ...metadata("paged-receipt"), record };
  const taskId = "a".repeat(32);
  const detail_ref = "/api/sessions/parent/messages/2";
  const opening = { ...toolUse("paged-receipt"), seq: 1, runtime_metadata };
  const settlement = { role: "tool" as const, type: "tool_result", seq: 2, runtime_metadata,
    content: "Preview of the original settlement", body_state: "preview" as const, detail_ref,
    tool_receipt_deferred: true as const, tool_context: [opening] };
  const reference = { seq: 2, type: "tool_result" as const, detail_ref, receipt: { kind: "bg" as const, task_id: taskId } };
  const cold = { role: "tool" as const, type: "tool_patch", seq: 4, runtime_metadata, content: { mode: "update", name: "Run tests" },
    tool_context: [opening], tool_context_refs: [reference] };
  const install = (row: MessageInput & { seq: number }) => applyTranscript("parent", {
    messages: [row], oldest_loaded_seq: row.seq, next_message_seq: 5, has_more_messages: true,
  });
  install(transition === "later reference" ? settlement : cold);
  const store = useSessionStore.getState();
  store.setBgTasks("parent", [task(taskId, "running")]);
  const project = () => nativeChatMessages(useSessionStore.getState().messages.parent)[0];
  const view = render(<MessageBubble sessionId="parent" message={project()} />);
  const cancel = screen.queryByTitle("Cancel this background task");
  if (transition !== "later reference") expect(cancel).toBeVisible();
  if (transition === "history prepend") {
    act(() => {
      expect(store.prependMessages("parent", [settlement], 2, true, {
        window: store.messageWindows.parent, beforeSeq: 4,
      })).toEqual({ state: "merged", added: 1 });
    });
    expect(useSessionStore.getState().messages.parent[0].runtime_metadata?.receipt).toEqual(reference.receipt);
  } else if (transition === "later reference") {
    install(cold);
  } else {
    install({ ...cold, tool_context_refs: [{ ...reference, receipt: undefined, receipt_deferred: true }] });
  }
  view.rerender(<MessageBubble sessionId="parent" message={project()} />);
  expect(screen.getByTitle("Cancel this background task")).toBeVisible();
  if (cancel) expect(screen.getByTitle("Cancel this background task")).toBe(cancel);
  if (transition !== "deferred reference") expect(project().tool_output_message?.content).toBe(settlement.content);
  expect(useSessionStore.getState().oldestSeq.parent).toBe(transition === "history prepend" ? 2 : 4);
  expect(fetch).not.toHaveBeenCalledWith(`${detail_ref}?view=browser`, expect.anything());
});

it.each(["reference", "standalone", "live"])("shares the original result and deferred receipt read for %s", async (variant) => {
  const record = { version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" } };
  const runtime_metadata = { ...metadata("deferred-receipt"), record };
  const ref = "/api/sessions/parent/messages/2";
  const taskId = "t".repeat(70_000);
  const running = task(taskId, "running");
  const opening = { ...toolUse("deferred-receipt"), seq: 1, runtime_metadata };
  const seq = variant === "reference" ? 3 : 2;
  const deferred = { body_state: "preview" as const, detail_ref: ref, tool_receipt_deferred: true as const };
  applyTranscript("parent", { oldest_loaded_seq: variant === "live" ? 1 : seq,
    next_message_seq: variant === "live" ? 2 : seq + 1, has_more_messages: true, messages: variant === "reference" ? [
    { role: "tool", type: "tool_patch", seq: 3, runtime_metadata, content: { mode: "update", name: "Run tests" },
      tool_context: [opening], tool_context_refs: [{ seq: 2, type: "tool_result", detail_ref: ref, receipt_deferred: true }] },
  ] : variant === "standalone" ? [{ role: "tool", type: "tool_result", seq: 2, runtime_metadata,
    content: "Preview of saved settlement", ...deferred, tool_context: [opening] }] : [opening] });
  if (variant === "live") handleWsMessage({ type: "tool_result", session_id: "parent", seq, runtime_metadata,
    output: "Preview of saved settlement", ...deferred });
  useSessionStore.getState().setBgTasks("parent", [running]);
  useSessionStore.getState().setAuxiliaryTaskFailure("parent", taskId, "Could not read summary");
  vi.mocked(fetch).mockImplementation(async (url) => url === `${ref}?view=browser`
    ? Response.json({ role: "tool", type: "tool_result", seq: 2, content: "Saved settlement",
      runtime_metadata: { ...runtime_metadata, receipt: { kind: "bg", task_id: taskId } } })
    : Response.json([running]));
  const [view] = nativeChatMessages(useSessionStore.getState().messages.parent);
  render(<><MessageBubble sessionId="parent" message={view} /><SessionAuxiliaryNotice sessionId="parent" /></>);
  expect(screen.queryByTitle("Cancel this background task")).toBeNull();
  expect(screen.getByText(/receipt is available in the full saved result/)).toBeVisible();
  expect(screen.getByText("Could not refresh background task details.")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: /^Result/ }));
  expect(await screen.findByTitle("Cancel this background task")).toBeVisible();
  expect(screen.getByText("Saved settlement")).toBeVisible();
  expect(screen.getByText("Could not read summary")).toBeVisible();
  await waitFor(() => expect(screen.queryByText("Could not refresh background task details.")).toBeNull());
  expect(vi.mocked(fetch).mock.calls.filter(([url]) => url === `${ref}?view=browser`)).toHaveLength(1);
  expect(useSessionStore.getState().oldestSeq.parent).toBe(variant === "live" ? 1 : seq);
});

it.each(["inline", "externalized", "settlement only"])("keeps the original delegation controls for %s", async (mode) => {
  const externalized = mode === "externalized";
  const record = { version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" } };
  const runtime_metadata = { ...metadata("late"), record };
  const ref = "/api/sessions/parent/messages/2";
  const request = externalized ? "Review this specific change " + "x".repeat(26_000) : "Review this specific change";
  const opening = { role: "assistant" as const, type: "tool_use", seq: 1, tool_name: "ACP tool", tool_input: {}, runtime_metadata };
  const patch = { role: "tool" as const, type: "tool_patch", seq: 2, runtime_metadata,
    content: { mode: "update", name: "mcp__ask_agent__ask", raw_input: {
      ServerName: "ask_agent", ToolName: "ask", Arguments: { name: "Vera", request },
    } } };
  const result = { role: "tool" as const, type: "tool_result", seq: 3, content: "Accepted", runtime_metadata: {
      ...runtime_metadata, receipt: { kind: "delegation", delegation_id: "child", work_id: "round" },
    } } as const;
  const messages = mode === "settlement only" ? [{ ...result, tool_context_deferred: true }] : externalized ? [{ ...result, tool_context: [opening, { ...patch,
    content: { mode: "update", name: "mcp__ask_agent__ask" }, body_state: "preview" as const,
    detail_ref: ref, tool_patch_omitted: ["raw_input" as const] }] }] : [opening, patch, result];
  applyTranscript("parent", { oldest_loaded_seq: mode === "inline" ? 1 : 3, next_message_seq: 4, messages });
  const delegation = { delegation_id: "child", sub_session_id: "child",
    parent_session_id: "parent", work_id: "round", target_agent_id: "vera-agent", target_agent_name: "Vera",
    request: "Review this specific change", state: "running" as const, created_at: "2026-10-14T00:00:00Z", finished_at: null, error: null };
  useSessionStore.setState({ connected: true, mainView: "chat", delegations: { parent: [delegation] } });
  const [view] = nativeChatMessages(useSessionStore.getState().messages.parent);
  let resolveContext!: (response: Response) => void;
  vi.mocked(fetch).mockImplementation(async (url) => {
    if (String(url).endsWith("/tool-context")) return new Promise((resolve) => { resolveContext = resolve; });
    if (url === `${ref}?view=browser`) return Response.json(patch);
    return Response.json(String(url).endsWith("/delegations") ? [delegation] : []);
  });
  render(<MessageBubble sessionId="parent" message={view} />);
  expect(screen.getByTitle("Open Vera's session")).toBeVisible();
  const cancel = screen.getByTitle("Cancel delegation");
  expect(cancel).toBeVisible();
  if (externalized) {
    fireEvent.click(screen.getByRole("button", { name: /mcp__ask_agent__ask/ }));
    fireEvent.click(screen.getByRole("button", { name: "View full message" }));
    expect(await screen.findByTitle(request)).toBeVisible();
  } else if (mode === "inline") {
    expect(screen.getByTitle(request)).toBeVisible();
  } else {
    expect(screen.getByText("Loading earlier saved tool fields…")).toBeVisible();
    await act(async () => resolveContext(Response.json({ message: result, predecessors: [opening, patch], references: [] })));
    expect(screen.getByTitle(request)).toBeVisible();
    expect(screen.getByTitle("Cancel delegation")).toBe(cancel);
  }
});

it.each(["live", "snapshot"])("keeps native helpers separate under repeated provider IDs in %s state", (mode) => {
  const old = { ...toolUse("native-old"), tool_name: "subagent:spawn_agent" };
  const fresh = { ...toolUse("native-new"), tool_name: "subagent:spawn_agent" };
  const runs: SubagentRun[] = [
    { task_id: "helper-old", tool_use_id: "item_0", tool_call_id: "native-old", runtime_metadata: old.runtime_metadata,
      status: "completed", name: "First helper", description: "First work", prompt: "First brief", summary: "First answer", steps: [] },
    { task_id: "helper-new", tool_use_id: "item_0", tool_call_id: "native-new", runtime_metadata: fresh.runtime_metadata,
      status: "running", name: "Second helper", description: "Second work", prompt: "Second brief", summary: "", steps: [] },
  ];
  if (mode === "live") {
    for (const run of runs) handleWsMessage({ type: "subagent", session_id: "parent", ...run });
  } else useSessionStore.getState().setSubagents("parent", runs);
  const rows = nativeChatMessages([old, fresh], Object.values(useSessionStore.getState().subagents.parent));
  const { container } = render(<>{rows.map((row) =>
    <MessageBubble key={row.runtime_metadata?.tool_call_id} sessionId="parent" message={row} />)}</>);
  const cards = container.querySelectorAll<HTMLElement>(".subagent-card");
  expect(within(cards[0]).getByText("done")).toBeVisible();
  expect(within(cards[0]).getByText("First answer")).toBeTruthy();
  expect(within(cards[1]).queryByText("done")).toBeNull();
  expect(within(cards[1]).getByText("Second work")).toBeTruthy();
});

it.each(["live", "snapshot"])("renders a running rollout-only helper at its original tool in %s state", (mode) => {
  const call: Message = { role: "assistant", type: "tool_use", seq: 1,
    tool_name: "subagent:spawn_agent", tool_use_id: "rollout-spawn", runtime_metadata: metadata("rollout-call"),
    tool_input: { agent_path: "/root/wire_probe", native_thread_id: "child" } };
  const run: SubagentRun = {
    task_id: "child", tool_use_id: "rollout-spawn", tool_call_id: "rollout-call", status: "running",
    runtime_metadata: call.runtime_metadata,
    name: "/root/wire_probe", description: "started: /root/wire_probe", prompt: "", summary: "", steps: [],
  };
  if (mode === "live") {
    handleWsMessage({ type: "tool_use", session_id: "parent", seq: 1, tool: call.tool_name,
      tool_use_id: call.tool_use_id, input: call.tool_input, runtime_metadata: call.runtime_metadata });
    handleWsMessage({ type: "subagent", session_id: "parent", ...run });
  } else {
    useSessionStore.getState().setMessages("parent", [call]);
    useSessionStore.getState().setSubagents("parent", [run]);
  }
  const state = useSessionStore.getState();
  const [row] = nativeChatMessages(state.messages.parent, Object.values(state.subagents.parent));
  const { container } = render(<MessageBubble sessionId="parent" message={row} />);
  const card = container.querySelector<HTMLElement>(".subagent-card")!;
  expect(card).toHaveClass("subagent-running");
  expect(within(card).getByRole("button", { name: /wire_probe/ })).toBeVisible();
  expect(within(card).getByText("started: /root/wire_probe")).toBeVisible();
});
