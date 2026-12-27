import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { Profiler } from "react";
import { VirtuosoMockContext } from "react-virtuoso";
import * as streamingText from "../hooks/useStreamingTextNode";
import { deferred } from "../test-support/deferred";
import { ChatTranscript } from "./ChatTranscript";
import { matchTranscriptTransfers, recordTranscriptOutput, emptyPausedOutput } from "./chatOutputVisibility";
import { mockChatViewport } from "./chatViewport.test-support";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { components } from "../api/contracts";
import { NativeSubagentCard } from "./SubagentCard";
import { shortToolAction, toolResultPresentation } from "./toolResultPresentation";
import { applySessionSnapshot } from "../lib/hydrateSession";
import * as nativeOutput from "../lib/nativeOutput";
import { useSessionStore, type Message, type SubagentRun } from "../stores/sessionStore";

const identity = (index: number, item = "live") => ({ request_id: "request", attempt_id: "attempt", native: {
  thread_id: `child-${index}`, turn_id: "turn", item_id: item, root_thread_id: "root", root_turn_id: "root-turn",
} });
const saved = (): Message[] => Array.from({ length: 200 }, (_, seq) => seq < 4
  ? { role: "system", type: "native_subagent", seq, runtime_metadata: identity(seq), tool_input: {
    task_id: `child-${seq}`, card_id: `card-${seq}`, status: "running", name: `Child ${seq}`,
    native_thread_id: `child-${seq}`, native_turn_id: "turn", summary: `Saved child ${seq}`,
  } }
  : { role: "assistant", type: "text", seq, content: `Root history ${seq}` });

beforeEach(() => {
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "projection-account" }, true);
  useSessionStore.getState().setMessages("session", saved());
  useSessionStore.getState().setActiveAttempt("session", { request_id: "request", attempt_id: "attempt" });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("only opens history on request and retires it on return or a same-key window replacement", async () => {
  const replies: ((response: Response) => void)[] = [];
  const get = vi.fn((_url: string, _init: RequestInit) => {
    const { promise, resolve } = deferred<Response>();
    replies.push(resolve);
    return promise;
  });
  vi.stubGlobal("fetch", get);
  render(<NativeSubagentCard sessionId="session" cardId="card-0" />);
  const toggle = screen.getByRole("button", { name: /Child 0/ });
  fireEvent.click(toggle);
  expect(get).not.toHaveBeenCalled();
  const log = () => screen.getByRole("button", { name: "View saved log" });
  fireEvent.click(log());
  expect(screen.queryByText("Saved child 0")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Back to summary" }));
  expect(get.mock.calls[0][1].signal?.aborted).toBe(true);
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  expect(log()).toHaveFocus();
  fireEvent.click(log());
  act(() => useSessionStore.setState({ messageWindows: { session: Symbol("replacement") } }));
  expect(get.mock.calls[1][1].signal?.aborted).toBe(true);
  await act(async () => replies.forEach(resolve => resolve(Response.json({ anchor_seq: 0,
    child: { ...saved()[0].tool_input, runtime_metadata: identity(0) },
    messages: [{ role: "assistant", type: "text", content: "Old history", seq: 2 }] }))));
  expect(get).toHaveBeenCalledTimes(2);
  expect(screen.queryByText("Old history")).toBeNull();
  expect(screen.queryByText("Back to summary")).toBeNull();
});

it("keeps expanded command audit rows and selection when a newly linked call precedes the cursor", async () => {
  const store = useSessionStore.getState();
  const source = { kind: "acp", session_id: "root", root_session_id: "root", input_group_id: "input",
    connection_generation: "connection" } as const;
  const attempt = { request_id: "request", attempt_id: "attempt" };
  const work = { kind: "command", card_id: "command", trigger_tool_call_id: "launch" } as const;
  const metadata = { ...attempt, record: { version: 1 as const, source, work, observation: {
    status: "failed", observation_status: "open", coverage: "partial", truncated: false, exit_code: 7,
    audit_evidence_seq: 3,
  } as const } };
  const card: Message = { role: "system", type: "native_subagent", seq: 4, runtime_metadata: metadata,
    tool_input: { card_id: work.card_id, name: "Antigravity native command", status: "failed" } };
  const launch: Message = { role: "assistant", type: "tool_use", seq: 1, tool_name: "run_command",
    runtime_metadata: { ...attempt, tool_call_id: "launch", record: { version: 1, source } } };
  const poll: Message = { ...launch, seq: 6, tool_name: "command_status", body_state: "preview",
    detail_ref: "/api/sessions/session/messages/6", tool_input: { CommandId: "preview" },
    runtime_metadata: { ...attempt, tool_call_id: "poll", record: { version: 1, source } } };
  const fullPoll = { ...poll, body_state: "inline", tool_input: { CommandId: "Selected audit body." } };
  const earlier: Message = { ...launch, seq: 2, tool_name: "command_status", tool_input: { CommandId: "Earlier query" },
    runtime_metadata: { ...launch.runtime_metadata!, tool_call_id: "earlier-poll" } };
  store.setMessages("session", [card]);
  expect(nativeOutput.nativeChatMessages(useSessionStore.getState().messages.session)).toHaveLength(1);
  let late = false;
  let releaseRefresh!: () => void;
  const refreshGate = new Promise<void>((resolve) => { releaseRefresh = resolve; });
  const fetchDetails = vi.fn(async (url: RequestInfo | URL) => {
    const path = new URL(String(url), "http://test");
    if (path.pathname.endsWith("/messages/6")) return Response.json(fullPoll);
    const cursor = path.searchParams.get("after_seq");
    if (late && cursor === null) await refreshGate;
    const message = cursor === null ? launch : late && cursor === "1" ? earlier : poll;
    return Response.json({ anchor_seq: 4, availability: "available", has_more: message !== poll,
      next_after_seq: message.seq, audit_through_seq: late ? 8 : 4,
      child: { status: "failed", runtime_metadata: metadata }, messages: [message] });
  });
  vi.stubGlobal("fetch", fetchDetails);
  render(<div data-testid="command-scroll"><NativeSubagentCard sessionId="session" cardId="command"
    owner={nativeOutput.nativeWorkKey(metadata)} /></div>);
  const button = screen.getByRole("button", { name: /Antigravity native command.*Exit code 7/ });
  fireEvent.click(button);
  expect(await screen.findByRole("button", { name: "run_command" })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "More saved items" }));
  const audit = await screen.findByRole("button", { name: "command_status" });
  const row = audit.closest(".rounded") as HTMLElement;
  fireEvent.click(audit);
  const full = await within(row).findByText(/Selected audit body\./);
  const range = document.createRange();
  range.selectNodeContents(full);
  const selection = document.getSelection()!;
  selection.removeAllRanges();
  selection.addRange(range);
  const scroll = screen.getByTestId("command-scroll");
  scroll.scrollTop = 180;
  late = true;
  try {
    act(() => store.setMessages("session", [card, { ...card, seq: 8,
      runtime_metadata: { ...metadata, record: { ...metadata.record, observation: {
        ...metadata.record.observation, audit_evidence_seq: 7, audit_tool_call_id: "earlier-poll",
      } } } }]));
    expect(full).toBeVisible();
    releaseRefresh();
    await waitFor(() => expect(screen.getAllByRole("button", { name: "command_status" })).toHaveLength(2));
    const [prior, current] = screen.getAllByRole("button", { name: "command_status" });
    expect(current).toBe(audit);
    fireEvent.click(prior);
    expect(screen.getByText(/Earlier query/)).toBeVisible();
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(audit).toHaveAttribute("aria-expanded", "true");
    expect(within(row).getByText(/Selected audit body\./)).toBe(full);
    expect(selection.toString()).toContain("Selected audit body.");
    expect(scroll.scrollTop).toBe(180);
    expect(screen.queryByRole("button", { name: /cancel|stop/i })).not.toBeInTheDocument();
    expect(fetchDetails.mock.calls.some(([url]) => String(url).includes("after_seq=1&audit_through_seq=8"))).toBe(true);
    expect(fetchDetails.mock.calls.some(([url]) => String(url).includes("after_seq=2&audit_through_seq=8"))).toBe(true);
  } finally {
    releaseRefresh();
    selection.removeAllRanges();
  }
});

it.each(["Check alpha logs", ""])("prefers the verified ACP task %j to the child description when collapsed", (task) => {
  const scope = { request_id: "request", attempt_id: "attempt" };
  const child: Message = { role: "system", type: "native_subagent", seq: 3, runtime_metadata: { ...scope,
    record: { version: 1, source: { kind: "acp", session_id: "reader", parent_session_id: "root", root_session_id: "root" },
      work: { card_id: "work" } } }, tool_input: { task_id: "reader", card_id: "work", status: "running",
      name: "Reader", description: "Research assistant", acp_dispatch_call: "dispatch" } };
  const invocation: Message = { role: "system", type: "native_subagent", seq: 2, runtime_metadata: scope,
    acp_subagent_invocation: true, tool_input: { task_id: "dispatch", card_id: "dispatch", tool_call_id: "dispatch",
      status: "unknown", name: "Log reader", description: task, acp_root: "root", acp_dispatch: ["work"] } };
  const rows = [invocation, child];
  useSessionStore.getState().setMessages("session", rows);
  const visible = nativeOutput.nativeChatMessages(rows);
  expect(visible).toHaveLength(1);
  render(<NativeSubagentCard sessionId="session" row={visible[0]} />);
  const toggle = screen.getByRole("button", { name: /Log reader/ });
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(toggle).toHaveTextContent(task || "Research assistant");
});

it("shows a cancelled dispatch without claiming the child stopped when the tool is off-page", () => {
  const row: Message = { role: "system", type: "native_subagent", seq: 5, acp_subagent_invocation: true,
    runtime_metadata: { request_id: "request", attempt_id: "attempt" },
    tool_input: { card_id: "call", tool_call_id: "call", task_id: "call", name: "Reader", status: "cancelled" } };
  useSessionStore.getState().setMessages("session", [row]);
  render(<NativeSubagentCard sessionId="session" row={row} />);
  expect(screen.getByRole("button", { name: /Reader.*Dispatch cancelled/ })).toBeVisible();
});

it("does not treat invocation metadata inside a saved card payload as browser provenance", () => {
  useSessionStore.getState().setMessages("session", [{ role: "system", type: "native_subagent", seq: 1,
    runtime_metadata: { request_id: "request", attempt_id: "attempt" },
    tool_input: { card_id: "legacy", tool_call_id: "legacy", task_id: "legacy", name: "Helper",
      status: "unknown", acp_subagent_invocation: true } }]);
  render(<NativeSubagentCard sessionId="session" cardId="legacy" />);
  fireEvent.click(screen.getByRole("button", { name: /Helper.*Unconfirmed/ }));
  expect(screen.queryByText(/Local transcript supplement is unavailable/)).not.toBeInTheDocument();
});

it.each(["same page", "older page"])("does not inherit invocation provenance across attempts from the %s", (mode) => {
  const first: Message = { role: "system", type: "native_subagent", seq: 1, acp_subagent_invocation: true,
    runtime_metadata: { request_id: "request", attempt_id: "proved" },
    tool_input: { card_id: "legacy", tool_call_id: "legacy", task_id: "legacy", name: "Proved helper", status: "unknown" } };
  const second: Message = { ...first, seq: 2, acp_subagent_invocation: undefined,
    runtime_metadata: { request_id: "request", attempt_id: "other" },
    tool_input: { ...first.tool_input, name: "Current helper" } };
  useSessionStore.getState().setMessages("session", mode === "same page" ? [first, second] : [second]);
  render(<NativeSubagentCard sessionId="session" row={second} />);
  if (mode === "older page") act(() => useSessionStore.getState().setMessages("session", [first, second]));
  fireEvent.click(screen.getByRole("button", { name: /Current helper.*Unconfirmed/ }));
  expect(screen.queryByText(/Local transcript supplement is unavailable/)).not.toBeInTheDocument();
});

it.each(["live", "reload"])("checks the ACP sender after replacements and appends, without inferring a final (%s)", mode => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "child", root_session_id: "root" },
    work: { card_id: "inspector" },
  } };
  const status = (seq: number, status: string): Message => ({ seq, role: "system", type: "native_subagent",
    runtime_metadata, tool_input: { task_id: "child", card_id: "inspector", name: "Inspector", status } });
  const part = (seq: number, message_id: string, content: string, patch?: object): Message => ({
    seq, role: "system", type: "text", runtime_metadata, content,
    tool_input: { acp_session_message: { message_id, mode: patch ? "patch" : "append", ...patch } },
  });
  const child = { sender_session_id: "child", recipient_session_id: "root", replace_content: true };
  const rows = [status(1, "running"), part(2, "a", "Replaced", child),
    part(3, "a", "Checking", { replace_content: true }), part(4, "a", " notes"),
    part(5, "b", "Parent instruction", { sender_session_id: "root", recipient_session_id: "child", replace_content: true }),
    part(6, "b", " continued"), part(7, "c", "Unknown", child), part(8, "c", "", { sender_session_id: null }),
    part(9, "d", "Unattributed"), status(10, "completed")];
  const store = useSessionStore.getState();
  store.setMessages("session", mode === "live" ? [rows[0]] : rows);
  const get = vi.fn();
  vi.stubGlobal("fetch", get);
  const { container } = render(<NativeSubagentCard sessionId="session" row={rows[0]} />);
  if (mode === "live") for (const row of rows.slice(1)) act(() => { store.addMessage("session", row); });
  expect(screen.getByText("Completed · No confirmed answer yet")).toBeVisible();
  expect(screen.queryByText("Checking notes")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /Inspector/ }));
  expect(screen.getByText("Observed output")).toBeVisible();
  expect(container.querySelector(".subagent-summary")?.textContent).toBe("Checking notes");
  expect(screen.queryByText(/^(Answer|Result)$/)).toBeNull();
  expect(get).not.toHaveBeenCalled();
});

it.each(["mcp__shop__inspect", "run_command"])("uses command evidence for %s exit codes", tool_name => {
  const result: Message = { role: "tool", type: "tool_result", seq: 2, tool_name, content: "",
    tool_input: { acp_output: "raw_output", _acp: { status: "completed" } }, tool_raw_output: { exit_code: 17 },
    runtime_metadata: { request_id: "request", attempt_id: "attempt", record: { version: 1,
      source: { kind: "acp", session_id: "child", root_session_id: "root" }, work: { card_id: "work" } } } };
  expect(toolResultPresentation(result).errored).toBe(tool_name === "run_command");
  expect(shortToolAction(result).outcome).toBe(tool_name === "run_command" ? "Failed · Exit 17" : undefined);
});

it("keeps the effective ACP selection across prepend and shows the latest append across messages", () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "child", root_session_id: "root" },
    work: { card_id: "reader" },
  } };
  const part = (seq: number, message_id: string, content: string, append = false): Message => ({
    seq, role: "system", type: "text", runtime_metadata, content, tool_input: { acp_session_message: {
      message_id, mode: append ? "append" : "patch", replace_content: !append, sender_session_id: "child" } },
  });
  const rows: Message[] = [{ seq: 2, type: "native_subagent", role: "system", runtime_metadata,
    tool_input: { task_id: "child", card_id: "reader", name: "ACP child session", status: "running" } },
    part(3, "a", "Selected"), part(4, "b", "Second")];
  const store = useSessionStore.getState();
  store.setMessages("session", []);
  store.installTranscript("session", { messages: rows, high: 4, oldestSeq: 2, hasMore: true });
  render(<NativeSubagentCard sessionId="session" row={rows[0]} />);
  const toggle = screen.getByRole("button");
  fireEvent.click(toggle);
  const node = screen.getByText("Selected").firstChild!;
  const selection = document.getSelection()!;
  selection.setBaseAndExtent(node, 0, node, 8);
  try {
    const before = useSessionStore.getState();
    act(() => { expect(store.prependMessages("session", [part(1, "a", "Superseded")], 1, false,
      { beforeSeq: 2, window: before.messageWindows.session })).toEqual({ state: "merged", added: 1 }); });
    const state = useSessionStore.getState();
    const pending = emptyPausedOutput();
    recordTranscriptOutput(pending, "session", state, before, matchTranscriptTransfers("session", state, before));
    expect(pending.helpers.size).toBe(0);
    expect(selection.toString()).toBe("Selected");
    expect(screen.getByText("Selected").firstChild).toBe(node);
  } finally { selection.removeAllRanges(); }
  fireEvent.click(toggle);
  act(() => { expect(store.addMessage("session", part(5, "a", " again", true))).toBe(true); });
  expect(screen.getByText("Selected again")).toBeVisible();
  expect(toggle).toHaveTextContent("Sub-agent");
  act(() => { store.addMessage("session", { ...rows[0], seq: 6, tool_input: { ...rows[0].tool_input,
    status: "failed", stop_reason: "max_tokens" } }); });
  expect(screen.getByText("Token limit reached")).toBeVisible();
});

it("measures only new characters of attributed ACP output and drops it when the sender is cleared", () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "child", root_session_id: "root" },
    work: { card_id: "reader" },
  } };
  const store = useSessionStore.getState();
  store.setMessages("session", [{ seq: 1, type: "native_subagent", role: "system", runtime_metadata,
    tool_input: { task_id: "child", card_id: "reader", status: "completed" } }]);
  const pending = emptyPausedOutput();
  const deliver = (seq: number, content: string, patch: object) => {
    const before = useSessionStore.getState();
    store.addMessage("session", { seq, role: "system", type: "text", content, runtime_metadata,
      tool_input: { acp_session_message: { message_id: "progress", ...patch } } });
    const state = useSessionStore.getState();
    recordTranscriptOutput(pending, "session", state, before, matchTranscriptTransfers("session", state, before));
    return [...pending.helpers.values()];
  };
  expect(deliver(2, "Step", { mode: "patch", replace_content: true, sender_session_id: "child" }))
    .toMatchObject([{ text: "Step", collapsed: { text: "", spans: [] } }]);
  pending.helpers.clear();
  expect(deliver(3, " one", { mode: "append" })).toMatchObject([{ text: "Step one", spans: [{ start: 4, end: 8 }] }]);
  expect(deliver(4, "", { mode: "patch", sender_session_id: null })).toEqual([]);
});

it("keeps an expanded ACP child, selection and scroll during parent output and detail paging", async () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "child", root_session_id: "root" },
    work: { card_id: "acp-child" },
  } };
  const content = "B".repeat(5000) + ".";
  const store = useSessionStore.getState();
  store.setMessages("acp-session", [
    { role: "system", type: "native_subagent", seq: 1, runtime_metadata, tool_input: {
      task_id: "child", card_id: "acp-child", status: "completed", name: "ACP child",
    } },
    { role: "assistant", type: "text", seq: 2, content, runtime_metadata },
  ]);
  const fetchDetails = vi.fn(async (url: RequestInfo | URL) => {
    const next = String(url).includes("after_seq=2");
    return Response.json({ anchor_seq: 1, availability: "available", has_more: !next, next_after_seq: next ? 3 : 2,
      child: { status: "completed", runtime_metadata },
      messages: [{ role: "assistant", type: "text", seq: next ? 3 : 2, content: next ? "Next saved item" : content, runtime_metadata }],
    });
  });
  vi.stubGlobal("fetch", fetchDetails);
  const { container } = render(<div data-testid="scroll-container"><NativeSubagentCard sessionId="acp-session" cardId="acp-child"
    owner={nativeOutput.nativeWorkKey(runtime_metadata)} /></div>);
  const disclosure = screen.getByRole("button", { name: /ACP child/ });
  await act(async () => { fireEvent.click(disclosure); });
  expect(fetchDetails).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "View saved log" }));
  const more = await screen.findByRole("button", { name: "More saved items" });
  const summary = within(screen.getByRole("region")).getByText(content);
  expect(summary.textContent).toBe(content);
  const range = document.createRange();
  range.selectNodeContents(summary);
  const selection = document.getSelection()!;
  selection.removeAllRanges();
  selection.addRange(range);
  const scroll = screen.getByTestId("scroll-container");
  scroll.scrollTop = 180;
  try {
    act(() => {
      store.appendStreamingText("acp-session", "Parent still streaming", {
        ...runtime_metadata, record: { version: 1, source: { kind: "acp", session_id: "root", root_session_id: "root" } },
      });
    });
    await act(async () => { fireEvent.click(more); });
    expect(await screen.findByText("Next saved item")).toBeInTheDocument();
    expect(disclosure).toHaveAttribute("aria-expanded", "true");
    expect(container.querySelector(".subagent-summary")).toBeNull();
    expect(summary).toBeVisible();
    expect(selection.toString()).toBe(content);
    expect(scroll.scrollTop).toBe(180);
    expect(fetchDetails).toHaveBeenCalledTimes(2);
  } finally {
    selection.removeAllRanges();
  }
});

it("shows only the completed work's ordered final fragments above its observed output", () => {
  const store = useSessionStore.getState();
  const text = (seq: number, content: string, phase: string, thread = "child-0"): Message => ({
    role: "assistant", type: "text", seq, content,
    runtime_metadata: { ...identity(0), native: { ...identity(0, String(seq)).native, thread_id: thread, phase } },
  });
  store.setMessages("session", [...saved(), text(200, "Checking", "commentary"),
    text(201, "All verified", "final_answer"), text(202, "Parent answer", "final_answer", "root"),
    text(203, "No edits", "final_answer"), { role: "tool", type: "tool_result", seq: 204, tool_name: "wait",
      runtime_metadata: { ...identity(0), native: { ...identity(0, "receipt").native, thread_id: "root" } },
      content: "Parent receipt" }, { ...saved()[0], seq: 205,
      tool_input: { ...saved()[0].tool_input, status: "completed" } }]);
  store.appendStreamingText("session", "Still streaming", identity(0, "unfinished"));
  useSessionStore.setState({ token: "" });
  const { container } = render(<NativeSubagentCard sessionId="session" cardId="card-0" />);
  expect(container.querySelector(".subagent-summary")?.textContent).toBe("All verified\n\nNo edits");
  fireEvent.click(screen.getByRole("button"));
  expect(container.querySelector(".subagent-detail")?.textContent).toMatch(/Result.*All verified\s+No edits\s+Observed output.*Checking/);
  expect(screen.getAllByText("All verified")).toHaveLength(1);
  expect(screen.getByText("Saved child 0")).toBeVisible();
  expect(screen.getByText("Still streaming")).toBeVisible();
  expect(screen.queryByText("Parent answer")).toBeNull();
  expect(screen.queryByText("Parent receipt")).toBeNull();
});

it("shows a newer tool activity instead of stale commentary and keeps early finals on a running work", () => {
  const store = useSessionStore.getState();
  const rows: Message[] = [saved()[0], { role: "assistant", type: "text", seq: 1,
    runtime_metadata: identity(0, "before"), content: "Old commentary" }, {
    role: "assistant", type: "tool_use", tool_name: "Read", seq: 2,
    runtime_metadata: { ...identity(0, "read"), tool_call_id: "read" },
  }];
  store.setMessages("session", rows);
  render(<NativeSubagentCard sessionId="session" cardId="card-0" />);
  expect(screen.getByText("Read")).toBeVisible();
  expect(screen.queryByText("Old commentary")).toBeNull();
  act(() => { store.addMessage("session", { seq: 3, type: "text", role: "assistant", content: "Early reply",
    runtime_metadata: { ...identity(0), native: { ...identity(0, "final").native, phase: "final_answer" } } }); });
  expect(screen.getByText("Early reply")).toBeVisible();
  expect(screen.getByRole("button", { name: /Running/ })).toBeVisible();
});

it("locates the full failed result outside the last three only on request", async () => {
  const rows: Message[] = [{ ...saved()[0], tool_input: { ...saved()[0].tool_input,
    status: "completed", steps: ["Old category"], description: "Inspect logs" } }];
  for (const [i, tool_name] of ["Bash", "Read", "Grep", "Glob"].entries()) {
    const runtime_metadata = { ...identity(0, String(i)), tool_call_id: "tool-" + i };
    rows.push({ role: "assistant", type: "tool_use", tool_name, seq: 1 + i * 2, runtime_metadata },
      { role: "tool", type: "tool_result", seq: 2 + i * 2, runtime_metadata,
        body_state: "preview", detail_ref: "/api/sessions/session/messages/" + (2 + i * 2),
        is_error: !i, content: i ? "ok" : "File unavailable" });
  }
  useSessionStore.getState().setMessages("session", rows);
  const get = vi.fn(async () => Response.json({ ...rows[2], body_state: "inline", content: "File unavailable. Missing input file" }));
  vi.stubGlobal("fetch", get);
  const { container } = render(<NativeSubagentCard sessionId="session" cardId="card-0" />);
  const card = screen.getByRole("button", { name: /Child 0.*Inspect logs.*Completed/ });
  fireEvent.click(card);
  expect(screen.getAllByRole("listitem").map(row => row.textContent)).toEqual(["Read", "Grep", "Glob"]);
  fireEvent.click(screen.getByRole("button", { name: "View error" }));
  expect(screen.getByText(/File unavailable/)).toBeVisible();
  expect(card).toHaveTextContent("Completed");
  expect(get).not.toHaveBeenCalled();
  fireEvent.click(within(container).getByRole("button", { name: /Bash.*Failed.*File unavailable/ }));
  expect(await screen.findByText(/Missing input file/)).toBeVisible();
  expect(get).toHaveBeenCalledExactlyOnceWith("/api/sessions/session/messages/2?view=browser", expect.anything());
});

it("keeps legacy waiting text as output even when the work has a terminal status", () => {
  useSessionStore.setState({ token: "" });
  useSessionStore.getState().setMessages("session", [{ ...saved()[0],
    tool_input: { ...saved()[0].tool_input, summary: "Wait returned", status: "completed" } }]);
  render(<NativeSubagentCard sessionId="session" cardId="card-0" />);
  fireEvent.click(screen.getByRole("button"));
  expect(screen.getByText("Wait returned")).toBeInTheDocument();
  expect(screen.getByText("Observed output")).toBeInTheDocument();
  expect(screen.queryByText("Result")).toBeNull();
});

it("reads a long saved window once across mounted historical cards", () => {
  const count = 16;
  const history: Message[] = Array.from({ length: 6_000 }, (_, seq) => {
    const index = seq % count;
    if (seq < count) return { role: "system", type: "native_subagent", seq, runtime_metadata: identity(index),
      tool_input: { card_id: `card-${index}`, status: "completed", name: `Historical child ${index}`,
        native_thread_id: `child-${index}`, native_turn_id: "turn" } };
    if (seq < 2 * count) return { role: "assistant", type: "text", seq,
      content: `Historical answer ${index}`, runtime_metadata: { ...identity(index), native: { ...identity(index, "saved").native, phase: "final_answer" } } };
    return { role: "assistant", type: "text", seq, content: `Root history ${seq}` };
  });
  let rowReads = 0;
  const messages = new Proxy(history, {
    get(target, key, receiver) {
      if (typeof key === "string" && /^\d+$/.test(key)) rowReads++;
      return Reflect.get(target, key, receiver);
    },
  });
  useSessionStore.setState({ messages: { session: messages } });
  const { container } = render(<>{Array.from({ length: count }, (_, index) =>
    <NativeSubagentCard key={index} sessionId="session" cardId={`card-${index}`} />)}</>);
  expect([...container.querySelectorAll(".subagent-summary")].map((row) => row.textContent))
    .toEqual(Array.from({ length: count }, (_, index) => `Historical answer ${index}`));
  expect(rowReads).toBeLessThanOrEqual(history.length);
});

it.each(["direct", "transcript"])("keeps four cards and two open readers stable across unrelated saved appends (%s)", async (entry) => {
  if (entry === "transcript") useSessionStore.setState({ activeSessionId: "session" });
  const store = useSessionStore.getState();
  const fetch = vi.fn(async (url: string) => {
    const i = Number(new URL(url, document.baseURI).pathname.split("/").at(-1));
    return Response.json({ anchor_seq: i, availability: "not_collected", messages: [], has_more: false,
      child: { ...saved()[i].tool_input, runtime_metadata: identity(i), status_seq: i } });
  });
  vi.stubGlobal("fetch", fetch);
  const commits: string[] = [];
  mockChatViewport();
  // Each card has one answer segment. Count renders of the actual text in
  // the virtual list as well as Profiler commits for the isolated subscriber.
  const answers = vi.spyOn(streamingText, "useStreamingTextNode");
  const { container } = entry === "transcript" ? render(
    <VirtuosoMockContext.Provider value={{ viewportHeight: 12000, itemHeight: 48 }}>
      <ChatTranscript sessionId="session" restoreInputDisabled={false} answerQuestion={vi.fn()} />
    </VirtuosoMockContext.Provider>
  ) : render(<>{[0, 1, 2, 3].map((i) =>
    <Profiler key={i} id={String(i)} onRender={id => commits.push(id)}>
      <NativeSubagentCard sessionId="session" cardId={`card-${i}`} />
    </Profiler>)}</>);
  if (entry === "transcript") fireEvent.click(screen.getByRole("button", { name: "Browse loaded content" }));
  await screen.findByText("Saved child 0");
  const cards = container.querySelectorAll<HTMLElement>(".subagent-card");
  expect(cards).toHaveLength(4);
  expect(fetch).not.toHaveBeenCalled();
  // Both detail pages supply work keys. Finish their subscriptions before counting commits.
  const readers = [cards[0], cards[1]];
  await act(async () => {
    for (const card of readers) fireEvent.click(within(card).getByRole("button"));
  });
  expect(fetch).not.toHaveBeenCalled();
  await act(async () => {
    for (const card of readers) fireEvent.click(within(card).getByRole("button", { name: "View saved log" }));
  });
  for (const card of readers) expect(within(card).getByText("Observed helper state: running")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(answers.mock.calls.map(([text]) => text)).toEqual(expect.arrayContaining(
    [0, 1, 2, 3].map(i => `Saved child ${i}`)));
  answers.mockClear();
  commits.length = 0;
  for (let seq = 200; seq < 220; seq++) act(() => store.addMessage("session", {
    role: "assistant", type: "text", seq, content: `Root progress ${seq}`,
  }));
  expect(commits).toEqual([]);
  expect(answers.mock.calls.filter(([text]) => text.startsWith("Saved child"))).toHaveLength(0);
  commits.length = 0;
  act(() => store.addMessage("session", { role: "assistant", type: "text", seq: 220,
    content: "Only first work", runtime_metadata: identity(0, "answer") }));
  act(() => store.addMessage("session", { ...saved()[0], seq: 221,
    tool_input: { ...saved()[0].tool_input, status: "completed" } }));
  // Mounting the newly collected detail has its own React commit.
  if (entry === "direct") expect(new Set(commits)).toEqual(new Set(["0"]));
  expect(answers.mock.calls.map(([text]) => text)).not.toContain("Only first work");
  expect(answers.mock.calls.filter(([text]) => /^Saved child [123]$/.test(text))).toHaveLength(0);
  expect(cards[0].isConnected && cards[1].isConnected).toBe(true);
  expect(cards[0].querySelector(".subagent-summary")).toBeNull();
  expect(within(cards[0]).getByRole("region")).toHaveTextContent("Only first work");
  expect(within(cards[0]).getByRole("region")).toHaveTextContent("Observed helper state: completed");
  expect(within(cards[1]).getByRole("region")).toHaveTextContent("Observed helper state: running");
  expect(fetch).toHaveBeenCalledTimes(2);
});

it("reuses delta admission and commits only the affected card across twenty live deltas", () => {
  const project = vi.spyOn(nativeOutput, "nativeCardState");
  const anchor = vi.spyOn(nativeOutput, "nativeDetailAnchor");
  const store = useSessionStore.getState();
  let rowReads = 0;
  const original = new Proxy(store.messages.session, {
    get(target, key, receiver) {
      if (typeof key === "string" && /^\d+$/.test(key)) rowReads++;
      return Reflect.get(target, key, receiver);
    },
  });
  useSessionStore.setState({ messages: { session: original } });
  const commits = vi.fn();
  const { container } = render(<>{[0, 1, 2, 3].map((index) =>
    <Profiler key={index} id={`card-${index}`} onRender={commits}>
      <NativeSubagentCard sessionId="session" cardId={`card-${index}`} />
    </Profiler>)}</>);
  const summaries = () => [...container.querySelectorAll(".subagent-summary")].map((row) => row.textContent);
  expect(summaries()).toEqual(["Saved child 0", "Saved child 1", "Saved child 2", "Saved child 3"]);
  expect(project).toHaveBeenCalledTimes(4);

  // Allow the first delta to prepare admission for this window.
  act(() => store.appendStreamingText("session", "x", identity(0)));
  rowReads = 0;
  commits.mockClear();
  project.mockClear(); anchor.mockClear();
  for (let index = 1; index < 20; index++) {
    act(() => store.appendStreamingText("session", "x", identity(0)));
  }
  expect(summaries()).toEqual(["x".repeat(20), "Saved child 1", "Saved child 2", "Saved child 3"]);
  expect(useSessionStore.getState().messages.session).toBe(original);
  expect.soft(rowReads).toBe(0);
  expect(commits.mock.calls.map(([card]) => card)).toEqual(Array(19).fill("card-0"));
  expect(project).not.toHaveBeenCalled();
  expect(anchor).not.toHaveBeenCalled();
});

it("updates the owner of an evicted preview at the shared item limit", () => {
  const store = useSessionStore.getState();
  store.appendStreamingText("session", "Oldest preview", identity(1));
  store.appendStreamingText("session", "Retained preview", identity(2));
  for (let index = 0; index < 30; index++) {
    store.appendStreamingText("session", "x", identity(0, `item-${index}`));
  }
  const commits = vi.fn();
  const { container } = render(<>
    {[0, 1, 2].map((index) => <Profiler key={index} id={`card-${index}`} onRender={commits}>
      <NativeSubagentCard sessionId="session" cardId={`card-${index}`} />
    </Profiler>)}
  </>);
  const summaries = () => [...container.querySelectorAll(".subagent-summary")].map((row) => row.textContent);
  expect(summaries().slice(1)).toEqual(["Oldest preview", "Retained preview"]);

  commits.mockClear();
  act(() => store.appendStreamingText("session", "Newest preview", identity(0, "newest")));
  expect(summaries()[0]).toMatch(/Newest preview$/);
  expect(summaries().slice(1)).toEqual(["Saved child 1", "Retained preview"]);
  expect(commits.mock.calls.map(([card]) => card).sort()).toEqual(["card-0", "card-1"]);
});

it("updates saved body, terminal status and snapshot facts after retaining the live preview", () => {
  const project = vi.spyOn(nativeOutput, "nativeCardState");
  const anchor = vi.spyOn(nativeOutput, "nativeDetailAnchor");
  const { container } = render(<NativeSubagentCard sessionId="session" cardId="card-0" />);
  act(() => useSessionStore.getState().appendStreamingText("session", "Live preview", identity(0)));
  expect(container.querySelector(".subagent-summary")?.textContent).toContain("Live preview");
  project.mockClear(); anchor.mockClear();

  act(() => useSessionStore.getState().addMessage("session", { role: "assistant", type: "text", seq: 200,
    content: "Collected answer", runtime_metadata: identity(0) }));
  expect(screen.getByText("Collected answer")).toBeInTheDocument();
  expect(screen.queryByText(/Live preview/)).not.toBeInTheDocument();
  expect(Object.values(useSessionStore.getState().streamingItems.session)).toHaveLength(0);
  act(() => useSessionStore.getState().addMessage("session", { role: "system", type: "native_subagent", seq: 201,
    runtime_metadata: identity(0), tool_input: { card_id: "card-0", status: "completed" } }));
  expect(screen.getByText("Completed · No confirmed answer yet")).toBeInTheDocument();
  act(() => useSessionStore.getState().setSubagents("session", [{ task_id: "child-0", card_id: "card-0", status: "running",
    native_thread_id: "child-0", native_turn_id: "turn", name: "Snapshot child", description: "Updated snapshot", prompt: "", summary: "", steps: [],
    runtime_metadata: identity(0) } as SubagentRun]));
  expect(screen.getByText("Snapshot child")).toBeInTheDocument();
  expect(screen.getByText("Completed · No confirmed answer yet")).toBeInTheDocument();
  expect(screen.queryByText("Collected answer")).toBeNull();
  expect(project.mock.calls.length).toBe(3);
  expect(anchor.mock.calls.length).toBe(3);
});

it("keeps card output session-scoped and rechecks admission after the history window changes", () => {
  const store = useSessionStore.getState();
  const first = identity(0);
  const other = identity(0, "another-item");
  const history = store.messages.session;
  store.setMessages("other-session", history);
  store.setActiveAttempt("other-session", first);
  const view = render(<NativeSubagentCard sessionId="session" cardId="card-0" />);
  const answer = () => view.container.querySelector(".subagent-summary")?.textContent;

  act(() => store.appendStreamingText("session", "Original preview", first));
  expect(answer()).toBe("Original preview");
  view.rerender(<NativeSubagentCard sessionId="other-session" cardId="card-0" />);
  act(() => store.appendStreamingText("session", " from the other view", first));
  expect(answer()).toBe("Saved child 0");
  act(() => store.appendStreamingText("other-session", "Other preview", first));
  expect(answer()).toBe("Other preview");
  view.rerender(<NativeSubagentCard sessionId="session" cardId="card-0" />);
  expect(answer()).toBe("Original preview from the other view");

  act(() => {
    store.installTranscript("session", { messages: [history[0],
      { role: "assistant", type: "text", seq: 200, content: "Complete collected answer", runtime_metadata: first },
    ], high: 200, oldestSeq: 0, hasMore: false });
    store.appendStreamingText("session", "Late collected item", first);
    store.appendStreamingText("session", "Continuation in a different item", other);
  });
  expect(answer()).toBe("Continuation in a different item");

  act(() => {
    store.addMessage("session", { role: "assistant", type: "text", seq: 201, content: "Complete continuation", runtime_metadata: other });
    store.addMessage("session", { role: "system", type: "native_subagent", seq: 202, runtime_metadata: first,
      tool_input: { card_id: "card-0", status: "failed", stop_reason: "native_interrupted" } });
    store.addMessage("session", { role: "system", type: "result", seq: 203, runtime_metadata: first });
    store.appendStreamingText("session", "Late terminal delta", identity(0, "third-item"));
  });
  expect(answer()).toBe("Complete continuation");
  expect(screen.getByText("Failed")).toBeVisible();
  expect(screen.getByText("Helper execution was interrupted")).toBeVisible();

  const next = { ...first, attempt_id: "next-attempt" };
  act(() => {
    store.setActiveAttempt("session", next);
    store.installTranscript("session", { messages: [{ ...history[0], seq: 204, runtime_metadata: next }],
      high: 204, oldestSeq: 204, hasMore: true });
    store.appendStreamingText("session", "Old attempt", first);
    store.appendStreamingText("session", "Current attempt", next);
  });
  expect(answer()).toBe("Current attempt");
  expect(screen.queryByText("Helper execution was interrupted")).not.toBeInTheDocument();
});

it("keeps an expanded work open and reads its newly paged persisted anchor", async () => {
  const store = useSessionStore.getState();
  store.installTranscript("session", { messages: saved().map((row) => ({ ...row, seq: row.seq! + 400 })), high: 599, oldestSeq: 400, hasMore: true });
  vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL) => Response.json({
    anchor_seq: String(url).includes("/200?") ? 200 : 400, availability: "collected", child: { status: "running" }, messages: [], has_more: false,
  })));
  const project = vi.spyOn(nativeOutput, "nativeCardState");
  const anchor = vi.spyOn(nativeOutput, "nativeDetailAnchor");
  render(<NativeSubagentCard sessionId="session" cardId="card-0" />);
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: /Child 0/ })); });
  expect(fetch).not.toHaveBeenCalled();
  await act(async () => { fireEvent.click(screen.getByText("View saved log")); });
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/native-details/400?"), expect.anything());
  project.mockClear(); anchor.mockClear();
  const page = Array.from({ length: 200 }, (_, index): Message => index === 0
    ? { role: "system", type: "native_subagent", seq: 200, runtime_metadata: identity(0), tool_input: { card_id: "card-0", status: "running", name: "Earlier name" } }
    : { role: "assistant", type: "text", seq: 200 + index, content: `Earlier root ${index}` });
  await act(async () => { store.prependMessages("session", page, 200, false,
    { beforeSeq: 400, window: useSessionStore.getState().messageWindows.session }); });
  expect(screen.getByRole("button", { name: /Child 0/ })).toHaveAttribute("aria-expanded", "true");
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/native-details/200?"), expect.anything());
  expect(project.mock.calls.length).toBe(1);
  expect(anchor.mock.calls.length).toBe(1);
});

it("reads saved helper details when a complete snapshot supplies the native turn", async () => {
  const sessionId = "snapshot-session";
  const runtime_metadata = identity(0, "saved");
  const run: SubagentRun = { task_id: "child-0", card_id: "card-0", status: "completed", name: "Child from snapshot",
    description: "", prompt: "", summary: "", steps: [], native_thread_id: "child-0", native_turn_id: null, runtime_metadata };
  const saved = { role: "assistant", type: "text", seq: 7, content: "Saved helper answer", runtime_metadata,
    body_state: "inline", identity_unavailable: false, attachments: [] } satisfies components["schemas"]["BrowserMessageContent"];
  const snapshot = { id: sessionId, messages: [saved], next_message_seq: 8, oldest_loaded_seq: 7, has_more_messages: false,
    dispatch_state: { generation: "cards", revision: 0, paused: false, active_request_id: null, active_operation: null, items: [] },
    active_attempt: null };
  const detail = { anchor_seq: saved.seq, availability: "available", messages: [saved], next_after_seq: saved.seq, has_more: false,
    child: { task_id: "child-0", native_thread_id: "child-0", native_turn_id: "turn", runtime_metadata,
      status: "unknown", name: "", description: "", prompt: "", summary: "", steps: [], display_truncated: false },
  } satisfies components["schemas"]["BrowserNativeDetailPage"];
  const fetchDetails = vi.fn(async () => Response.json(detail));
  vi.stubGlobal("fetch", fetchDetails);
  applySessionSnapshot(sessionId, { ...snapshot, subagents: [run] });
  render(<NativeSubagentCard sessionId={sessionId} cardId="card-0" />);

  const toggleCard = () => fireEvent.click(screen.getByRole("button", { name: /Child from snapshot/ }));
  await act(async () => { toggleCard(); });
  expect(screen.getByText("No saved reference is available for this helper yet.")).toBeInTheDocument();
  expect(fetchDetails).not.toHaveBeenCalled();
  toggleCard();

  act(() => { applySessionSnapshot(sessionId, { ...snapshot, subagents: [{ ...run, native_turn_id: "turn" }] }); });
  await act(async () => { toggleCard(); });
  expect(fetchDetails).not.toHaveBeenCalled();
  await act(async () => { fireEvent.click(screen.getByText("View saved log")); });
  expect(fetchDetails).toHaveBeenCalledExactlyOnceWith(`/api/sessions/${sessionId}/native-details/7?view=browser`,
    expect.objectContaining({ headers: { Authorization: "Bearer projection-account" } }));
  const savedDetails = screen.getByRole("region", { name: "Saved helper details" });
  expect(within(savedDetails).getByText("Saved helper answer")).toBeInTheDocument();
});
