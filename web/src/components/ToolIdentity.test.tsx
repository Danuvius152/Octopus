import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { MessageBubble } from "./MessageBubble";
import { useSessionStore, type BgTask, type Message, type SubagentRun } from "../stores/sessionStore";
import type { ToolReceipt } from "../api";
import { handleWsMessage } from "../hooks/useWebSocket";
import { deferred as pendingResponse } from "../test-support/deferred";
import { applyTranscript } from "../lib/transcript";
import { nativeChatMessages } from "../lib/nativeOutput";
import { groupOrdinarySteps } from "../lib/ordinarySteps";
import savedReads from "../lib/agyReadProjection.json";
import type { MessageInput } from "../lib/turnOutcome";
import { SessionAuxiliaryNotice } from "./SessionAuxiliaryNotice";
import { recordTranscriptOutput, emptyPausedOutput } from "./chatOutputVisibility";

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

it.each(["live", "reload"])("keeps large reads but drops the group after a clipped change descriptor (%s)", mode => {
  const reads = savedReads as unknown as MessageInput[];
  const patch = { seq: 9, type: "tool_patch" as const, runtime_metadata: reads[4].runtime_metadata!,
    body_state: "preview" as const, detail_ref: "/api/sessions/parent/messages/9",
    content: { mode: "update" as const }, tool_patch_omitted: ["content" as const] };
  const large = { ...patch, seq: 5, role: "tool" as const, tool_name: "read_file",
    detail_ref: "/api/sessions/parent/messages/5", tool_input: { _acp: { version: 1, kind: "read", status: "completed" } } };
  const initial = reads.map(row => row.seq === 5 ? large : row);
  const rows = () => {
    const saved = useSessionStore.getState().messages.parent;
    return groupOrdinarySteps(nativeChatMessages(saved), saved).rows;
  };
  applyTranscript("parent", { oldest_loaded_seq: 1, next_message_seq: 9, messages: initial });
  expect(rows()[0].group?.summary).toBe("Read 2");
  if (mode === "live") handleWsMessage({ ...patch, session_id: "parent", tool: "read_file", tool_input: {} });
  else applyTranscript("parent", { oldest_loaded_seq: 1, next_message_seq: 10, messages: [
    ...initial, { ...patch, role: "tool", tool_name: "read_file", tool_input: {} },
  ] });
  expect(rows().map(row => row.seq)).toEqual([1, 3]);
});

it.each([
  ["File unavailable", "File unavailable"],
  ["Permission denied\nsecond line", "Permission denied"],
  ["password abc123", ""],
  ["echo secret\nsecond line", ""],
])("keeps a safe error and exit visible for %s", (content, preview) => {
  const runtime_metadata = { ...metadata("cmd"), native: { thread_id: "root", root_thread_id: "root",
    turn_id: "turn", root_turn_id: "turn", item_id: "cmd" } };
  const rows = nativeChatMessages([
    { seq: 1, type: "tool_use", role: "assistant", tool_name: "Bash", runtime_metadata },
    { seq: 2, type: "tool_result", role: "tool", runtime_metadata, is_error: true, content,
      tool_input: { native_item: { type: "commandExecution", id: "cmd", status: "failed", exitCode: 7 } } },
  ]);
  render(<MessageBubble sessionId="parent" message={rows[0]} />);
  const heading = screen.getByRole("button", { name: /Bash Failed · Exit 7/ });
  expect(heading).toHaveAccessibleName(("Bash Failed · Exit 7 " + preview).trim());
  expect(heading).not.toHaveTextContent(/secret|abc123|second line/);
  fireEvent.click(heading);
  expect(screen.getByText(content, { normalizer: text => text })).toBeVisible();
});

it("keeps Claude Bash returns distinct from confirmed exits, and hides compound commands until opened", () => {
  const rows = ["normal output", "work moved to background"].flatMap((content, i): Message[] => {
    const runtime_metadata = { ...metadata(String(i)), record: {
      version: 1 as const, source: { kind: "claude" as const, session_id: "root" },
    } };
    return [
      { role: "assistant", type: "tool_use", seq: i*2, tool_name: "Bash", runtime_metadata,
        tool_input: { command: "echo secret\necho another" } },
      { role: "tool", type: "tool_result", seq: i*2+1, runtime_metadata, is_error: false, content },
    ];
  });
  render(<>{nativeChatMessages(rows).map(message => <MessageBubble key={message.seq} sessionId="parent" message={message} />)}</>);
  const buttons = screen.getAllByRole("button", { name: "Bash Tool returned" });
  expect(buttons).toHaveLength(2);
  expect(screen.queryByText(/secret|Exit|background/)).toBeNull();
  fireEvent.click(buttons[1]);
  expect(screen.getByText("work moved to background")).toBeVisible();
  expect(screen.getByText(/secret/)).toBeVisible();
});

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
  const details = screen.getAllByRole("button", { name: "Tool details" });
  expect(details).toHaveLength(2);
  fireEvent.click(details[1]);
  expect(screen.getByText(/pytest tests\//, { selector: "pre" })).toBeVisible();
});

it("shows an exact-call failure without borrowing an identically named task", () => {
  const failed = { ...result("call-failed", "bg-live"), is_error: true, content: "Command rejected" };
  useSessionStore.getState().setMessages("parent", [toolUse("call-failed"), failed]);
  useSessionStore.getState().setBgTasks("parent", [task("bg-live", "running")]);
  render(<MessageBubble sessionId="parent" message={toolUse("call-failed")} />);
  expect(screen.getByText("Background command failed to start")).toBeTruthy();
  expect(screen.queryByTitle("Cancel this background task")).toBeNull();
});

it.each([false, true])("keeps sensitive command arguments out of the launch heading (settled=%s)", settled => {
  const opening = { ...toolUse("private"), seq: 1, tool_input: { command: "echo password abc123\necho second" } };
  const rows = settled ? [opening, { ...result("private", "job"), is_error: false, seq: 2 }] : [opening];
  useSessionStore.getState().setMessages("parent", rows);
  render(<MessageBubble sessionId="parent" message={nativeChatMessages(rows)[0]} />);
  const launch = screen.getByRole("button", { name: /mcp__bg__run/ });
  expect(launch).not.toHaveTextContent(/abc123|second/);
  fireEvent.click(launch);
  expect(screen.getByText(/abc123/, { selector: "pre" })).toBeVisible();
});

it("keeps a newly emitted bg call pending until its own receipt arrives", () => {
  useSessionStore.getState().setBgTasks("parent", [task("unrelated", "running")]);
  render(<MessageBubble sessionId="parent" message={toolUse("call-pending")} />);
  expect(screen.getByText("Waiting for background task receipt…")).toBeTruthy();
  expect(screen.queryByTitle("Cancel this background task")).toBeNull();
});

it("replaces the legacy start headers only after the matching task is displayed", () => {
  const start = { ...toolUse("old"), seq: 1 };
  const saved = { ...result("old", "ours"), seq: 2, is_error: false };
  const rows = [start, saved];
  useSessionStore.getState().setMessages("parent", rows);
  render(<MessageBubble sessionId="parent" message={nativeChatMessages(rows)[0]} />);
  expect(screen.getByText("mcp__bg__run")).toBeVisible();
  expect(screen.queryByText("Tool details")).toBeNull();
  act(() => useSessionStore.getState().setBgTasks("parent", [task("ours", "running")]));
  expect(screen.getByTitle("Cancel this background task")).toBeVisible();
  expect(screen.queryByText("mcp__bg__run")).toBeNull();
  expect(screen.queryByText(saved.content!)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Tool details" }));
  expect(screen.getByText(saved.content!)).toBeVisible();
  expect(screen.getByText(/pytest tests\//, { selector: "pre" })).toBeVisible();
});

it.each(["bg", "delegation", "deferred"] as const)("retains selected arguments through a %s receipt and summary", variant => {
  const bg = variant !== "delegation";
  const tool_name = bg ? "mcp__bg__run" : "mcp__ask_agent__ask";
  const runtime_metadata = { ...metadata("start"), record: bg ? {
    version: 1 as const, source: { kind: "claude" as const, session_id: "root" },
  } : undefined };
  const opening: Message = { ...toolUse("start"), tool_name, seq: 1, runtime_metadata,
    tool_input: bg ? { command: "echo selected" } : { name: "Vera", request: "Review selected text" } };
  const receipt: ToolReceipt = bg ? { kind: "bg", task_id: "ours" } : { kind: "delegation", delegation_id: "child", work_id: "ours" };
  const finish: Message = { ...result("start", "ours"), seq: 2, tool_name, is_error: false,
    content: "Task accepted", runtime_metadata: { ...runtime_metadata, receipt } };
  const show = (rows: Message[]) => <MessageBubble sessionId="parent" message={nativeChatMessages(rows)[0]} />;
  useSessionStore.getState().setMessages("parent", [opening]);
  const view = render(show([opening]));
  const button = screen.getByRole("button", { name: new RegExp(tool_name) });
  button.focus();
  fireEvent.click(button);
  const text = screen.getByText(/selected/, { selector: "pre" }).firstChild!;
  const start = text.textContent!.indexOf("selected");
  const selection = document.getSelection()!;
  selection.setBaseAndExtent(text, start, text, start + 8);
  if (variant === "deferred") {
    const pending: Message = { ...finish, runtime_metadata, tool_receipt_deferred: true, content: "Preview…",
      body_state: "preview", detail_ref: "/api/sessions/parent/messages/2" };
    act(() => useSessionStore.getState().setMessages("parent", [opening, pending]));
    view.rerender(show([opening, pending]));
    expect(screen.getByRole("button", { name: /^Result/ })).toHaveAttribute("aria-expanded", "false");
    expect(button).toHaveFocus();
    expect(selection.toString()).toBe("selected");
  }
  const rows = [opening, finish];
  act(() => useSessionStore.getState().setMessages("parent", rows));
  view.rerender(show(rows));
  expect(button).toHaveFocus();
  expect(selection.toString()).toBe("selected");
  act(() => {
    if (bg) useSessionStore.getState().setBgTasks("parent", [task("ours", "running")]);
    else useSessionStore.getState().setDelegations("parent", [{ delegation_id: "child", work_id: "ours",
      sub_session_id: "child", parent_session_id: "parent", target_agent_name: "Vera", target_agent_id: "vera",
      request: "Review selected text", state: "running", created_at: "2026-10-14T00:00:00Z", finished_at: null, error: null }]);
  });
  expect(screen.getByTitle(bg ? "Cancel this background task" : "Cancel delegation")).toBeVisible();
  expect(button).toHaveFocus();
  expect(button).toHaveAttribute("aria-expanded", "true");
  expect(selection.anchorNode).toBe(text);
  expect(selection.toString()).toBe("selected");
});

it("keeps the open call and settlement in place when a background summary arrives", () => {
  const rows = [{ ...toolUse("early"), seq: 1 }, { ...result("early", "ours"), seq: 2, is_error: false }];
  useSessionStore.getState().setMessages("parent", rows);
  render(<MessageBubble sessionId="parent" message={nativeChatMessages(rows)[0]} />);
  const heading = screen.getByRole("button", { name: /mcp__bg__run.*Tool returned/ });
  heading.focus();
  fireEvent.click(heading);
  const settlement = screen.getByText(rows[1].content!);
  expect(screen.getByText(/pytest tests\//, { selector: "pre" })).toBeVisible();
  act(() => useSessionStore.getState().setBgTasks("parent", [task("ours", "running")]));
  expect(screen.getByRole("button", { name: "Tool details", expanded: true })).toBe(heading);
  expect(heading).toHaveFocus();
  expect(settlement).toBeVisible();
});

it("keeps conflicting receipts away from both same-command tasks", () => {
  const rows = [toolUse("conflict"), result("conflict", "first"), result("conflict", "second")]
    .map((row, seq) => ({ ...row, seq }));
  useSessionStore.getState().setMessages("parent", rows);
  useSessionStore.getState().setBgTasks("parent", [task("first", "running"), task("second", "running")]);
  render(<MessageBubble sessionId="parent" message={nativeChatMessages(rows)[0]} />);
  expect(screen.queryByTitle("Cancel this background task")).toBeNull();
  expect(screen.getByText("mcp__bg__run")).toBeVisible();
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

it.each([
  ["reference", "open"], ["standalone", "open"], ["live", "open"],
  ["standalone", "close"], ["reference", "move focus"], ["live", "reopen"],
])("shares the original result and deferred receipt read for %s (%s)", async (variant, intent) => {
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
  const response = pendingResponse<Response>();
  vi.mocked(fetch).mockImplementation(async (url) => url === `${ref}?view=browser`
    ? response.promise
    : Response.json([running]));
  const [view] = nativeChatMessages(useSessionStore.getState().messages.parent);
  render(<><MessageBubble sessionId="parent" message={view} /><SessionAuxiliaryNotice sessionId="parent" /><input /></>);
  expect(screen.queryByTitle("Cancel this background task")).toBeNull();
  expect(screen.getByText(/receipt is available in the full saved result/)).toBeVisible();
  expect(screen.getByText("Could not refresh background task details.")).toBeVisible();
  const result = screen.getByRole("button", { name: /^Result/ });
  result.focus();
  fireEvent.click(result);
  if (intent !== "open") fireEvent.click(result);
  if (intent === "reopen") fireEvent.click(result);
  const open = intent === "open" || intent === "reopen";
  expect(result).toHaveAttribute("aria-expanded", String(open));
  const editor = screen.getByRole("textbox");
  if (intent === "move focus") editor.focus();
  response.resolve(Response.json({ role: "tool", type: "tool_result", seq: 2, content: "Saved settlement",
    runtime_metadata: { ...runtime_metadata, receipt: { kind: "bg", task_id: taskId } } }));
  expect(await screen.findByTitle("Cancel this background task")).toBeVisible();
  const heading = screen.getByRole("button", { name: /^Result/, expanded: open });
  expect(heading).toBe(result);
  expect(intent === "move focus" ? editor : heading).toHaveFocus();
  if (open) expect(screen.getByText("Saved settlement", { selector: "pre span" })).toBeVisible();
  else expect(screen.queryByText("Saved settlement", { selector: "pre span" })).toBeNull();
  expect(screen.getByText("Could not read summary")).toBeVisible();
  act(() => useSessionStore.getState().setAuxiliaryTaskFailure("parent", taskId, undefined));
  expect(screen.getByRole("button", { name: "Tool details", expanded: open })).toBe(heading);
  expect(intent === "move focus" ? editor : heading).toHaveFocus();
  if (!open) fireEvent.click(heading);
  expect(screen.getByText("Saved settlement")).toBeVisible();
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
    fireEvent.click(screen.getByRole("button", { name: "Tool details" }));
    fireEvent.click(screen.getByRole("button", { name: "View full message" }));
    expect(await screen.findByTitle(request)).toBeVisible();
  } else if (mode === "inline") {
    expect(screen.getByTitle(request)).toBeVisible();
    expect(screen.queryByText("mcp__ask_agent__ask")).toBeNull();
    expect(screen.queryByText("Accepted")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Tool details" }));
    expect(screen.getByText("Accepted")).toBeVisible();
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
  expect(cards).toHaveLength(2);
  const first = within(cards[0]).getByRole("button", { name: /First helper.*First brief.*Completed · No confirmed answer yet/ });
  const second = within(cards[1]).getByRole("button", { name: /Second helper.*Second brief.*Running/ });
  expect(screen.queryByText("First answer")).toBeNull();
  expect(within(cards[1]).getByText("Second work")).toBeVisible();
  fireEvent.click(first);
  expect(within(cards[0]).getByText("Observed output")).toBeVisible();
  expect(within(cards[0]).getByText("First answer")).toBeVisible();
  expect(within(cards[0]).queryByText(/^(Answer|Result)$/)).toBeNull();
  expect(second).toHaveAttribute("aria-expanded", "false");
  fireEvent.click(second);
  expect(screen.getAllByText("First answer")).toHaveLength(1);
  expect(within(cards[1]).queryByText("First answer")).toBeNull();
});

it("keeps a completed rollout summary out of the collapsed output measurement", () => {
  const call = { ...toolUse("legacy"), seq: 1, tool_name: "subagent:spawn_agent" };
  const store = useSessionStore.getState();
  store.setMessages("parent", [call]);
  const before = useSessionStore.getState();
  store.upsertSubagent("parent", { task_id: "child", tool_call_id: "legacy", runtime_metadata: call.runtime_metadata,
    name: "Reader", status: "completed", summary: "Legacy text", description: "", prompt: "", steps: [] });
  const pending = emptyPausedOutput();
  recordTranscriptOutput(pending, "parent", useSessionStore.getState(), before, new Map());
  expect([...pending.helpers.values()]).toMatchObject([{ text: "Legacy text", collapsed: { text: "", spans: [] } }]);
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
  const toggle = within(card).getByRole("button", { name: /wire_probe.*Running/ });
  expect(toggle).not.toHaveTextContent(/started:|\/root/);
  expect(toggle.querySelector(".subagent-description")).toBeNull();
  expect(within(card).getByText("started: /root/wire_probe")).toBeVisible();
  fireEvent.click(toggle);
  expect(within(card).getByRole("listitem")).toHaveTextContent("started: /root/wire_probe");
  expect(within(card).getByText("/root/wire_probe")).toBeVisible();
});

it("distinguishes an in-progress read from an unknown settlement and preserves its interim output", () => {
  const runtime_metadata = { ...metadata("reader"), record: { version: 1 as const,
    source: { kind: "acp" as const, session_id: "root", root_session_id: "root" } } };
  const opening: Message = { seq: 1, role: "assistant", type: "tool_use", tool_name: "read_file", runtime_metadata,
    tool_input: { _acp: { kind: "read", version: 1, status: "in_progress" } } };
  const update: Message = { seq: 2, role: "tool", type: "tool_patch", runtime_metadata,
    tool_patch: { mode: "update", raw_output: "reading first line" } };
  const renderRows = (...rows: Message[]) =>
    <MessageBubble sessionId="parent" message={nativeChatMessages([opening, update, ...rows])[0]} />;
  const view = render(renderRows());
  fireEvent.click(screen.getByRole("button", { name: "read_file Running" }));
  expect(screen.getByText(/reading first line/)).toBeVisible();
  view.rerender(renderRows({ seq: 3, role: "tool", type: "tool_result", content: "", runtime_metadata, is_error: false,
    tool_input: { acp_output: "raw_output", _acp: { version: 1, kind: "read", status: "unknown" } } }));
  expect(screen.getByRole("button", { name: "read_file Unknown" })).toHaveAttribute("aria-expanded", "true");
});

it.each([false, true])("checks legacy delegation receipts even without preview arguments (conflict=%s)", async conflict => {
  const detail_ref = "/api/sessions/parent/messages/1";
  const open: Message = { seq: 1, role: "assistant", type: "tool_use", tool_name: "mcp__ask_agent__ask",
    body_state: "preview", detail_ref, tool_input: { preview: "…" }, runtime_metadata: metadata("ask") };
  const receipt = (seq: number, work_id: string): Message => ({ seq, role: "tool", type: "tool_result",
    is_error: false, content: "Started", runtime_metadata: metadata("ask", { kind: "delegation", delegation_id: "child", work_id }) });
  const rows = [open, receipt(2, "ours"), ...(conflict ? [receipt(3, "wrong")] : [])];
  const rounds = ["wrong", "ours"].map(work_id => ({ delegation_id: "child", work_id, sub_session_id: "child",
    parent_session_id: "parent", target_agent_name: "Vera", target_agent_id: "vera", request: "Inspect",
    state: "running" as const, created_at: "2026-10-14T00:00:00Z", finished_at: null, error: null }));
  useSessionStore.setState({ messages: { parent: rows }, delegations: { parent: rounds } });
  vi.mocked(fetch).mockImplementation(async () => Response.json(rounds));
  render(<MessageBubble sessionId="parent" message={nativeChatMessages(rows)[0]} />);
  if (conflict) {
    expect(screen.queryByTitle("Cancel delegation")).toBeNull();
    expect(screen.getByText("mcp__ask_agent__ask")).toBeVisible();
  } else {
    expect(screen.getByTitle("Open Vera's session")).toBeVisible();
    expect(screen.getByRole("button", { name: "Tool details" })).toBeVisible();
    await act(async () => fireEvent.click(screen.getByTitle("Cancel delegation")));
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/delegations/child/cancel"),
      expect.objectContaining({ body: expect.stringContaining('"work_id":"ours"') }));
  }
  expect(vi.mocked(fetch).mock.calls.some(([url]) => String(url).startsWith(detail_ref))).toBe(false);
});

it("retires both deferred readers when the transcript window changes under the same call", () => {
  const runtime_metadata = { ...metadata("same-call"),
    record: { version: 1 as const, source: { kind: "claude" as const, session_id: "root" } } };
  const opening = { ...toolUse("same-call"), seq: 0, runtime_metadata };
  const settlement: Message = { role: "tool", type: "tool_result", seq: 1, runtime_metadata,
    content: "Preview…", body_state: "preview", detail_ref: "/api/sessions/parent/messages/1", tool_receipt_deferred: true };
  const response = pendingResponse<Response>();
  vi.mocked(fetch).mockReturnValue(response.promise);
  applyTranscript("parent", { messages: [opening, settlement], oldest_loaded_seq: 0, next_message_seq: 2 });
  const [view] = nativeChatMessages(useSessionStore.getState().messages.parent);
  render(<MessageBubble sessionId="parent" message={view} />);
  const call = screen.getByRole("button", { name: /mcp__bg__run/ });
  const result = screen.getByRole("button", { name: /^Result/ });
  fireEvent.click(call);
  fireEvent.click(result);
  expect(call).toHaveAttribute("aria-expanded", "true");
  expect(result).toHaveAttribute("aria-expanded", "true");
  act(() => useSessionStore.setState({ messageWindows: { parent: Symbol("replacement") } }));
  expect(screen.getByRole("button", { name: /mcp__bg__run/, expanded: false })).not.toBe(call);
  expect(screen.getByRole("button", { name: /^Result/, expanded: false })).not.toBe(result);
  expect(screen.queryByText("Loading full message…")).toBeNull();
});

it("waits for a deferred delegation receipt and exposes only the exact same-name round", async () => {
  const record = { version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" } };
  const runtime_metadata = { ...metadata("ask"), record };
  const open: Message = { seq: 1, role: "assistant", type: "tool_use", tool_name: "mcp__ask_agent__ask",
    tool_input: { name: "Vera", request: "Inspect" }, runtime_metadata };
  const detail_ref = "/api/sessions/parent/messages/2";
  const preview: Message = { seq: 2, role: "tool", type: "tool_result", body_state: "preview", detail_ref,
    content: "Partial receipt", runtime_metadata, tool_receipt_deferred: true };
  const rounds = ["wrong", "ours"].map(work_id => ({ delegation_id: "child", work_id, sub_session_id: "child",
    parent_session_id: "parent", target_agent_name: "Vera", target_agent_id: "vera", request: "Inspect",
    state: "running" as const, created_at: "2026-10-14T00:00:00Z", finished_at: null, error: null }));
  useSessionStore.setState({ delegations: { parent: rounds } });
  vi.mocked(fetch).mockImplementation(async url => String(url).startsWith(detail_ref)
    ? Response.json({ ...preview, content: "Started round", tool_receipt_deferred: false, body_state: "inline",
      runtime_metadata: { ...runtime_metadata, receipt: { kind: "delegation", delegation_id: "child", work_id: "ours" } } })
    : Response.json(rounds));
  render(<MessageBubble sessionId="parent" message={nativeChatMessages([open, preview])[0]} />);
  expect(screen.queryByTitle("Cancel delegation")).toBeNull();
  const call = screen.getByRole("button", { name: /mcp__ask_agent__ask/ });
  const result = screen.getByRole("button", { name: /Result.*Partial/ });
  fireEvent.click(result);
  const cancel = await screen.findByTitle("Cancel delegation");
  expect(screen.getByRole("button", { name: /mcp__ask_agent__ask/, expanded: false })).toBe(call);
  expect(screen.getByRole("button", { name: "Tool details", expanded: true })).toBe(result);
  expect(screen.getByText("Started round")).toBeVisible();
  await act(async () => fireEvent.click(cancel));
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/delegations/child/cancel"),
    expect.objectContaining({ body: expect.stringContaining('"work_id":"ours"') }));
});
