import { useLayoutEffect, useRef } from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { NativeSubagentDetails } from "./NativeSubagentDetails";
import { useSessionStore } from "../stores/sessionStore";
import { handleWsMessage } from "../hooks/useWebSocket";
import { applyTranscript } from "../lib/transcript";

const page = (text: string, anchor = 1, seq = 2) => ({ anchor_seq: anchor,
  child: { task_id: "child", native_thread_id: "child", native_turn_id: "turn", status: "interrupted", stop_reason: "parent_done" },
  availability: "available", messages: [{ role: "assistant", type: "text", content: text, seq }],
  next_after_seq: seq, has_more: false });
const respond = (value: unknown) => new Response(JSON.stringify(value), { headers: { "Content-Type": "application/json" } });

beforeEach(() => {
  useSessionStore.setState({ token: "owned", accountGeneration: 1, connected: true, dispatchGeneration: "same-service", messages: {}, subagents: {},
    messageWindows: { s: Symbol("original window") }, lastAppliedSeq: { s: 10 } });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); vi.useRealTimers(); });

// A layout-time snapshot of the public reader catches stale content before
// passive effects can hide it. No reader internals are exposed to the test.
function NativeView({ anchorSeq, commits }: { anchorSeq: number; commits: string[] }) {
  useSessionStore((state) => state.messageWindows.s);
  const element = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => { commits.push(element.current!.textContent ?? ""); });
  return <div ref={element}><NativeSubagentDetails sessionId="s" anchorSeq={anchorSeq} /></div>;
}

test.each(["success", "failure", "loading"])("hides an old native reader's %s on the first new-anchor render", async (state) => {
  const responses: ((response: Response) => void)[] = [];
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => { responses.push(resolve); })));
  const commits: string[] = [];
  const view = render(<NativeView anchorSeq={1} commits={commits} />);
  expect(screen.getByRole("status")).toHaveTextContent("Loading saved details");
  if (state !== "loading") await act(async () => {
    responses[0](state === "success" ? respond(page("Old saved body")) : new Response("Old failure", { status: 503 }));
  });
  if (state === "success") expect(screen.getByText("Old saved body")).toBeVisible();
  if (state === "failure") expect(screen.getByRole("alert")).toHaveTextContent("503");
  commits.length = 0;
  view.rerender(<NativeView anchorSeq={7} commits={commits} />);
  expect(commits[0]).not.toMatch(/Old saved body|503|Loading saved details/);
  expect(responses).toHaveLength(2);
  if (state === "loading") await act(async () => { responses[0](respond(page("Retired saved body"))); });
  expect(screen.getByRole("status")).toHaveTextContent("Loading saved details");
  expect(screen.queryByText("Retired saved body")).not.toBeInTheDocument();
  await act(async () => { responses[1](respond(page("Current saved body", 7))); });
  expect(screen.getByText("Current saved body")).toBeVisible();
});

test("saved details render separately from the main transcript and leave its high water alone", async () => {
  const fetch = vi.fn().mockResolvedValue(respond(page("Saved partial")));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  expect(await screen.findByText("Saved partial")).toBeInTheDocument();
  expect(screen.getByText(/parent has consumed/i)).toBeInTheDocument();
  expect(fetch.mock.calls[0][0]).toContain("/api/sessions/s/native-details/1");
  expect(useSessionStore.getState().messages).toEqual({});
  expect(useSessionStore.getState().lastAppliedSeq.s).toBe(10);
});

test("shows truncation for the original helper live and after refreshing its saved prefix", async () => {
  const metadata = (truncated: boolean, state = "open", attempt = "attempt") => ({
    request_id: "request", attempt_id: attempt, record: {
      version: 1, source: { kind: "acp", session_id: "child", root_session_id: "root" },
      work: { card_id: "child" }, observation: { status: state === "open" ? "running" : "completed",
        observation_status: state, coverage: "partial", truncated },
    },
  });
  const saved = (truncated: boolean) => {
    const first = page("Saved child prefix");
    const runtime_metadata = metadata(truncated, truncated ? "closed" : "open");
    return { ...first, child: { ...first.child, runtime_metadata },
      messages: first.messages.map((row) => ({ ...row, runtime_metadata: metadata(false) })) };
  };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(respond(saved(false))).mockResolvedValueOnce(respond(saved(true))));
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  expect(await screen.findByText("Saved child prefix")).toBeVisible();
  const notice = /Helper history was truncated/;
  expect(screen.queryByText(notice)).not.toBeInTheDocument();
  const frame = { type: "subagent", session_id: "s", task_id: "child", card_id: "child", status: "running" };
  act(() => handleWsMessage({ ...frame, runtime_metadata: metadata(true, "open", "other-attempt") }));
  expect(screen.queryByText(notice)).not.toBeInTheDocument();
  act(() => handleWsMessage({ ...frame, runtime_metadata: metadata(true) }));
  expect(screen.getByText(notice)).toBeVisible();
  expect(screen.getByText("Saved child prefix")).toBeVisible();
  act(() => useSessionStore.setState({ subagents: {} }));
  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  expect(await screen.findByText(notice)).toBeVisible();
  expect(screen.getByText("Saved child prefix")).toBeVisible();
});

test("shows the ACP source and closed state together after the original helper closes live", async () => {
  const saved = page("Saved ACP child output");
  const runtime_metadata = {
    request_id: "request", attempt_id: "attempt", record: {
      version: 1, source: { kind: "acp", session_id: "child", root_session_id: "root" },
      work: { card_id: "child" },
    },
  };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(respond({
    ...saved,
    child: { ...saved.child, status: "running", stop_reason: null, runtime_metadata: { ...runtime_metadata, record: {
      ...runtime_metadata.record,
      observation: { status: "running", observation_status: "open", coverage: "partial", truncated: false },
    } } },
    messages: saved.messages.map((row) => ({ ...row, runtime_metadata })),
  })));
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  expect(await screen.findByText("Saved ACP child output")).toBeVisible();
  const coverage = /Only part of this helper’s history was collected/;
  expect(screen.getByText("Observed helper state: running")).toBeVisible();
  expect(screen.queryByText(coverage)).not.toBeInTheDocument();
  const closed = {
    ...runtime_metadata, record: { ...runtime_metadata.record, observation: {
      status: "completed", stop_reason: "end_turn", observation_status: "closed", coverage: "partial", truncated: false,
    } },
  };
  const frame = { type: "subagent", session_id: "s", task_id: "child", card_id: "child", status: "completed" };
  act(() => handleWsMessage({ ...frame, runtime_metadata: { ...closed, attempt_id: "other-attempt" } }));
  expect(screen.getByText("Observed helper state: running")).toBeVisible();
  expect(screen.queryByText(coverage)).not.toBeInTheDocument();
  act(() => handleWsMessage({ ...frame, runtime_metadata: closed }));
  expect(screen.getByText("Observed helper state: completed (end_turn)")).toBeVisible();
  expect(screen.queryByText("Observed helper state: running")).not.toBeInTheDocument();
  expect(screen.getByText(coverage)).toHaveTextContent("Showing saved ACP records. Local transcript supplement is unavailable.");
  expect(screen.getByText("Saved ACP child output")).toBeVisible();
  expect(screen.queryByText(/history was truncated|history was not collected/)).not.toBeInTheDocument();
});

test.each(["open", "closed"])("keeps saved ACP state ahead of an older live cache (%s)", async (phase) => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", record: {
    version: 1, source: { kind: "acp", session_id: "child", root_session_id: "root" },
    work: { card_id: "child" },
  } };
  act(() => handleWsMessage({ type: "subagent", session_id: "s", task_id: "child", card_id: "child",
    runtime_metadata: { ...runtime_metadata, record: { ...runtime_metadata.record, observation: {
      status: "running", observation_status: "open", coverage: "partial", truncated: false,
    } } } }));
  const saved = page("");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(respond({ ...saved, availability: "not_collected", messages: [],
    child: { ...saved.child, status: "completed", stop_reason: "end_turn", runtime_metadata: {
      ...runtime_metadata, record: { ...runtime_metadata.record, observation: {
        status: "completed", stop_reason: "end_turn", observation_status: phase, coverage: "partial", truncated: false,
      } },
    } },
  })));
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  expect(await screen.findByText("Observed helper state: completed (end_turn)")).toBeVisible();
  expect(screen.getByText(/Helper history was not collected/)).toBeVisible();
  if (phase === "closed") expect(screen.getByText(/Local transcript supplement is unavailable/)).toBeVisible();
});

test("saved helper tool calls show arguments without raw audit data", async () => {
  const parameters = { pattern: "original input", id: "business-id", nullable: null, request_context: { request_id: "business-request" } };
  const input = { ...parameters, native_item: { type: "mcpToolCall", id: "native-audit-id", arguments: parameters } };
  const fetch = vi.fn().mockResolvedValue(respond({ ...page(""), messages: [{ role: "assistant", type: "tool_use",
    tool_name: "mcp__wiki__search", tool_input: input, seq: 2, runtime_metadata: { request_id: "request", attempt_id: "attempt",
      native: { thread_id: "child", turn_id: "turn", root_thread_id: "root", root_turn_id: "turn", item_id: "native-audit-id" } } }] }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  const primary = await screen.findByText(/"pattern": "original input"/, { selector: ".tool-detail" });
  expect(primary.textContent).toBe(JSON.stringify(parameters, null, 2));
  expect(screen.queryByText("Raw tool data", { exact: true })).not.toBeInTheDocument();
  expect(screen.queryByLabelText("Raw tool input")).not.toBeInTheDocument();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(useSessionStore.getState().messages).toEqual({});
});

test("folded child result and patch open the original saved sequences", async () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call", record: {
    version: 1, source: { kind: "acp", session_id: "child", root_session_id: "root", input_group_id: "group" },
    work: { card_id: "child" },
  } };
  const first = page("", 1, 4);
  const start = { role: "assistant", type: "tool_use", seq: 2, tool_name: "Inspect file", runtime_metadata };
  const result = { role: "tool", type: "tool_result", seq: 3, content: "Saved result preview…", runtime_metadata };
  const patch = { role: "tool", type: "tool_patch", seq: 4, content: { mode: "update" },
    runtime_metadata, tool_patch_omitted: ["raw_input"] };
  const preview = (row: { seq: number }) => ({ ...row, body_state: "preview", detail_ref: `/api/sessions/s/messages/${row.seq}` });
  const fetch = vi.fn().mockResolvedValueOnce(respond({ ...first, child: { ...first.child, runtime_metadata }, messages: [
    start, preview(result), preview(patch),
  ] })).mockResolvedValueOnce(respond({ ...result, content: "Complete result for this child" }))
    .mockResolvedValueOnce(respond({ ...patch, tool_patch_omitted: undefined,
      content: { mode: "update", raw_input: ["Full saved patch data"] } }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  expect(await screen.findByText(/Inspect file/)).toBeVisible();
  const [resultButton, patchButton] = screen.getAllByRole("button", { name: "View full message" });
  fireEvent.click(resultButton);
  expect(await screen.findByText("Complete result for this child")).toBeVisible();
  fireEvent.click(patchButton);
  expect(await screen.findByText(/Full saved patch data/, { selector: ".tool-detail" })).toBeVisible();
  expect(fetch.mock.calls.slice(1).map(([url]) => url)).toEqual([
    "/api/sessions/s/messages/3?view=browser", "/api/sessions/s/messages/4?view=browser",
  ]);
});

test("an open work reader shows a thinking block as soon as it is saved", async () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "child", root_session_id: "root" },
    work: { card_id: "child" },
  } };
  const first = page("", 1, 2);
  const fetch = vi.fn().mockResolvedValue(respond({ ...first, child: { ...first.child, runtime_metadata },
    messages: [], next_after_seq: null, availability: "not_collected" }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  expect(await screen.findByText(/Helper history was not collected/)).toBeVisible();
  useSessionStore.getState().setActiveAttempt("s", { request_id: "request", attempt_id: "attempt" });
  const frame = { session_id: "s", runtime_metadata, content: "Saved child thinking",
    tool_input: { provider: "antigravity-cli", thinking_block_id: "block" } };
  act(() => handleWsMessage({ ...frame, type: "assistant_thinking_delta" }));
  act(() => handleWsMessage({ ...frame, type: "assistant_thinking", seq: 11 }));
  expect(screen.getByText("Saved child thinking")).toBeVisible();
  expect(screen.queryByText(/Helper history was not collected/)).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(1);
});

test.each([true, false])("waits for a contiguous message body before applying live appends (unread=%s)", async (unread) => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "child", root_session_id: "root" },
    work: { card_id: "child" },
  } };
  const patch = (mode: "patch" | "append", message_id = "note") => ({ acp_session_message: {
    message_id, mode, ...(mode === "patch" ? { replace_content: true } : {}),
  } });
  const first = page("", 1, 2);
  const saved = { ...first, child: { ...first.child, runtime_metadata }, has_more: unread, messages: [
    { role: "system", type: "text", content: "Old", seq: 2, runtime_metadata, tool_input: patch("patch") },
  ] };
  const fetch = vi.fn().mockResolvedValueOnce(respond(saved)).mockResolvedValueOnce(respond({ ...saved,
    messages: [{ ...saved.messages[0], content: "New", seq: 4 }], next_after_seq: 4, has_more: false,
  }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  expect(await screen.findByText("Old")).toBeVisible();
  useSessionStore.getState().setActiveAttempt("s", { request_id: "request", attempt_id: "attempt" });
  const frame = { type: "assistant_text", session_id: "s", runtime_metadata };
  act(() => {
    handleWsMessage({ ...frame, seq: 11, content: " tail", tool_input: patch("append") });
    handleWsMessage({ ...frame, seq: 12, content: "Other message", tool_input: patch("patch", "other") });
  });
  expect(screen.getByText("Other message")).toBeVisible();
  if (unread) {
    expect(screen.queryByText("Old tail")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "More saved items" }));
    expect(await screen.findByText("New tail")).toBeVisible();
  } else {
    expect(screen.getByText("Old tail")).toBeVisible();
  }
});

test("the first work page folds saved snapshot updates for its visible calls", async () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "child", root_session_id: "root" },
    work: { card_id: "child" },
  } };
  const opening = { role: "assistant" as const, type: "tool_use", seq: 2, tool_name: "Inspect",
    tool_input: { earlier: true }, runtime_metadata };
  const late = { role: "tool" as const, type: "tool_patch", seq: 9, runtime_metadata,
    content: { mode: "update", raw_input: { latest: false } } };
  const result = { role: "tool" as const, type: "tool_result", seq: 8, runtime_metadata, content: "Saved settlement" };
  applyTranscript("s", { messages: [result, late], oldest_loaded_seq: 8, next_message_seq: 11, has_more_messages: true });
  const first = page("", 1, 2);
  const fetch = vi.fn().mockResolvedValueOnce(respond({ ...first, child: { ...first.child, runtime_metadata },
    messages: [opening], has_more: true })).mockResolvedValueOnce(respond({ ...first,
    child: { ...first.child, runtime_metadata }, messages: [result, late], next_after_seq: 9, has_more: false }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  expect(await screen.findByText(/"latest": false/)).toBeVisible();
  expect(screen.getByText("Saved settlement")).toBeVisible();
  expect(screen.queryByText(/"earlier": true/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "More saved items" }));
  expect(fetch.mock.calls[1][0]).toContain("after_seq=2");
  expect(await screen.findByText(/"latest": false/)).toBeVisible();
});

test("a saved child page advances its cursor without hiding a known same-sequence patch field", async () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "child", root_session_id: "root" },
    work: { card_id: "child" },
  } };
  const opening = { role: "assistant" as const, type: "tool_use", seq: 2, tool_name: "Inspect", runtime_metadata };
  const state = page("First page", 1, 51);
  const first = { ...state, child: { ...state.child, runtime_metadata },
    messages: [opening, ...state.messages.map((row) => ({ ...row, runtime_metadata }))], has_more: true };
  const next = { role: "tool" as const, type: "tool_patch", seq: 52, runtime_metadata,
    content: { mode: "update", name: "Updated" }, body_state: "preview", tool_patch_omitted: ["raw_input"],
    detail_ref: "/api/sessions/s/messages/52" };
  const fetch = vi.fn().mockResolvedValueOnce(respond(first))
    .mockResolvedValueOnce(respond({ ...first, messages: [next], next_after_seq: 52 }))
    .mockResolvedValueOnce(respond({ ...first, messages: [], next_after_seq: null, has_more: false }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  expect(await screen.findByText("First page")).toBeVisible();
  act(() => handleWsMessage({ ...next, session_id: "s", body_state: undefined, detail_ref: undefined, tool_patch_omitted: undefined,
    content: { ...next.content, raw_input: { kept: false } } }));
  expect(screen.getByText(/"kept": false/)).toBeVisible();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "More saved items" })));
  expect(fetch.mock.calls[1][0]).toContain("after_seq=51");
  expect(screen.getByText(/"kept": false/)).toBeVisible();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "More saved items" })));
  expect(fetch.mock.calls[2][0]).toContain("after_seq=52");
});

test("child pages resolve successive deferred rows for the same call without advancing the cursor", async () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "child", root_session_id: "root" },
    work: { card_id: "child" },
  } };
  const opening = { role: "assistant", type: "tool_use", seq: 2, tool_name: "Read", runtime_metadata };
  const result = { role: "tool", type: "tool_result", seq: 3, content: "Saved child result", runtime_metadata };
  const firstPatch = { role: "tool", type: "tool_patch", seq: 52, runtime_metadata,
    content: { mode: "update", raw_input: { path: "/new-read" } } };
  const secondPatch = { ...firstPatch, seq: 102, content: { mode: "update", name: "Renamed child tool" } };
  const first = page("First child page", 1, 51);
  const state = { ...first, child: { ...first.child, runtime_metadata }, has_more: true };
  const fetch = vi.fn().mockResolvedValueOnce(respond({ ...state,
    messages: first.messages.map((row) => ({ ...row, runtime_metadata })) }))
    .mockResolvedValueOnce(respond({ ...state, messages: [{ ...firstPatch, tool_context_deferred: true }], next_after_seq: 52 }))
    .mockResolvedValueOnce(respond({ message: firstPatch, predecessors: [opening, result], references: [] }))
    .mockResolvedValueOnce(respond({ ...state, messages: [{ ...secondPatch, tool_context_deferred: true }], next_after_seq: 102 }))
    .mockResolvedValueOnce(respond({ message: secondPatch, predecessors: [opening, result, firstPatch], references: [] }))
    .mockResolvedValueOnce(respond({ ...state, messages: [], next_after_seq: null, has_more: false }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  fireEvent.click(await screen.findByRole("button", { name: "More saved items" }));
  expect(await screen.findByText("Saved child result")).toBeVisible();
  expect(screen.getByText(/new-read/)).toBeVisible();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "More saved items" })));
  expect(fetch.mock.calls[4]?.[0]).toBe("/api/sessions/s/messages/102/tool-context");
  expect(screen.getByText(/Renamed child tool/)).toBeVisible();
  expect(screen.getByText(/new-read/)).toBeVisible();
  expect(screen.getByText("Saved child result")).toBeVisible();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "More saved items" })));
  expect(fetch.mock.calls[5][0]).toContain("after_seq=102");
  expect(useSessionStore.getState().messages).toEqual({});
});

test("a verified later child basis supplies current fields if an earlier context read fails", async () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "child", root_session_id: "root" },
    work: { card_id: "child" },
  } };
  const opening = { role: "assistant", type: "tool_use", seq: 2, tool_name: "Read", tool_input: { path: "/old-read" }, runtime_metadata };
  const result = { role: "tool", type: "tool_result", seq: 3, content: "Saved result", runtime_metadata };
  const patch = (seq: number, fields: Record<string, unknown>) => ({ role: "tool", type: "tool_patch", seq, runtime_metadata,
    content: { mode: "update", ...fields } });
  const latestInput = patch(4, { raw_input: { path: "/latest-read" } });
  const earlier = patch(52, { name: "Child read" });
  const later = patch(102, { raw_output: "Latest saved output" });
  const first = page("First child page", 1, 51);
  const state = { ...first, child: { ...first.child, runtime_metadata }, has_more: true };
  let finishEarlier!: (response: Response) => void;
  const fetch = vi.fn().mockResolvedValueOnce(respond({ ...state,
    messages: first.messages.map((row) => ({ ...row, runtime_metadata })) }))
    .mockResolvedValueOnce(respond({ ...state, messages: [{ ...earlier, tool_context_deferred: true }], next_after_seq: 101 }))
    .mockImplementationOnce(() => new Promise((resolve) => { finishEarlier = resolve; }))
    .mockResolvedValueOnce(respond({ ...state, messages: [{ ...later, tool_context_deferred: true }], next_after_seq: 104, has_more: false }))
    .mockResolvedValueOnce(respond({ message: later, predecessors: [opening, result, latestInput, earlier], references: [] }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  fireEvent.click(await screen.findByRole("button", { name: "More saved items" }));
  await screen.findByText(/Loading earlier saved tool fields/);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "More saved items" })));
  expect(screen.getByText("Latest saved output")).toBeVisible();
  expect(screen.getByText(/latest-read/)).toBeVisible();
  expect(screen.queryByText(/old-read/)).toBeNull();
  await act(async () => finishEarlier(new Response("", { status: 503 })));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByText(/latest-read/)).toBeVisible();
  expect(screen.getByText("Latest saved output")).toBeVisible();
  expect(fetch.mock.calls[3][0]).toContain("after_seq=101");
});

test("a collected preview expands its original full message without fetching unrelated bodies", async () => {
  const first = page("Child preview…");
  const fetch = vi.fn().mockResolvedValueOnce(respond({ ...first, messages: first.messages.map((message) => ({
    ...message, body_state: "preview", detail_ref: "/api/sessions/s/messages/2" })) }))
    .mockResolvedValueOnce(respond({ role: "assistant", type: "text", seq: 2, content: "Complete collected child body",
      tool_input: { native_item: { type: "agentMessage", text: "Complete collected child body" },
        request_context: { source: "human", content: "Complete collected child body" } } }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  expect(await screen.findByText("Child preview…")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][0]).toContain("view=browser");
  fireEvent.click(screen.getByRole("button", { name: "View full message" }));
  expect(await screen.findByText("Complete collected child body")).toBeVisible();
  expect(screen.getAllByText(/Complete collected child body/)).toHaveLength(1);
  expect(fetch.mock.calls[1][0]).toBe("/api/sessions/s/messages/2?view=browser");
  expect(useSessionStore.getState().messages).toEqual({});
});

test("an unavailable native association expands original identity and content without changing live state", async () => {
  const first = page("Unavailable original association");
  const identity = { request_id: "r", attempt_id: "a", native: {
    thread_id: "Original native helper identity", turn_id: "turn", root_thread_id: "root", root_turn_id: "turn" } };
  const fetcher = vi.fn().mockResolvedValueOnce(respond({ ...first,
    child: { ...first.child, native_thread_id: identity.native.thread_id },
    messages: [{ role: "system", type: "notice", seq: 2, content: "Unavailable original association",
      body_state: "preview", identity_unavailable: true, detail_ref: "/api/sessions/s/messages/2" }] }))
    .mockResolvedValueOnce(respond({ role: "assistant", type: "text", seq: 2,
      content: "Complete original child content", runtime_metadata: identity }));
  vi.stubGlobal("fetch", fetcher);
  const live = useSessionStore.getState().subagents;
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  fireEvent.click(await screen.findByRole("button", { name: "View full message" }));
  expect(await screen.findByText(/Complete original child content/)).toBeVisible();
  expect(screen.getByText(/Original native helper identity/)).toBeVisible();
  expect(screen.queryByRole("button", { name: "Submit" })).not.toBeInTheDocument();
  expect(useSessionStore.getState().messages).toEqual({});
  expect(useSessionStore.getState().subagents).toBe(live);
});

test.each(["refresh", "reconnect", "target", "reopen", "account", "service"])("%s invalidates a late page", async (change) => {
  let resolveOld!: (response: Response) => void;
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveOld = resolve; }))
    .mockImplementation(() => Promise.resolve(respond(page("Current saved body", change === "target" ? 7 : 1))));
  vi.stubGlobal("fetch", fetch);
  const view = render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  if (change === "refresh") fireEvent.click(screen.getByText("Refresh details"));
  else if (change === "reconnect") act(() => {
    useSessionStore.getState().setConnected(false);
    useSessionStore.getState().setConnected(true);
  });
  else if (change === "target") view.rerender(<NativeSubagentDetails sessionId="new-session" anchorSeq={7} />);
  else if (change === "account") act(() => useSessionStore.getState().setToken("new-owned-account"));
  else if (change === "service") act(() => useSessionStore.setState({ dispatchGeneration: "new-service" }));
  else {
    view.unmount();
    render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  }
  expect(fetch.mock.calls[0][1]?.signal?.aborted).toBe(true);
  expect(fetch.mock.calls[1][1]?.signal?.aborted).toBe(false);
  expect(await screen.findByText("Current saved body")).toBeInTheDocument();
  await act(async () => { resolveOld(respond(page("Stale old body"))); });
  expect(screen.queryByText("Stale old body")).not.toBeInTheDocument();
  expect(screen.getByText("Current saved body")).toBeInTheDocument();
});

test("A→B→A cancels old reads and keeps the current reader loading through late content and failure", async () => {
  const responses: ((response: Response) => void)[] = [];
  // The transport still delivers late results after cancellation.
  const fetch = vi.fn<typeof globalThis.fetch>(() => new Promise<Response>((resolve) => { responses.push(resolve); }));
  vi.stubGlobal("fetch", fetch);
  const view = render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  let body!: ReadableStreamDefaultController<Uint8Array>;
  const stream = new ReadableStream<Uint8Array>({ start(controller) { body = controller; } });
  await act(async () => { responses[0](new Response(stream)); });

  view.rerender(<NativeSubagentDetails sessionId="s" anchorSeq={7} />);
  view.rerender(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  expect(responses).toHaveLength(3);
  expect(fetch.mock.calls.map(([, init]) => init?.signal?.aborted)).toEqual([true, true, false]);

  await act(async () => {
    body.enqueue(new TextEncoder().encode(JSON.stringify(page("Retired A body"))));
    body.close();
    responses[1](new Response(null, { status: 503 }));
  });
  expect(screen.queryByText("Retired A body")).not.toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.getByRole("status")).toHaveTextContent("Loading saved details");

  await act(async () => { responses[2](respond(page("Current A body"))); });
  expect(screen.getByText("Current A body")).toBeVisible();
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

test.each(["headers", "body"])("ends a saved-detail read at the 30-second deadline while waiting for %s and can retry", async (phase) => {
  vi.useFakeTimers();
  vi.spyOn(AbortSignal, "timeout").mockImplementation((delay) => {
    const deadline = new AbortController();
    setTimeout(() => deadline.abort(new DOMException("Saved detail read timed out.", "TimeoutError")), delay);
    return deadline.signal;
  });
  const fetch = vi.fn<typeof globalThis.fetch>().mockImplementationOnce(async (_url, init) => {
    const signal = init?.signal;
    if (phase === "headers") return new Promise<Response>((_resolve, reject) => {
      signal?.addEventListener("abort", () => reject(signal.reason), { once: true });
    });
    await new Promise((resolve) => setTimeout(resolve, 20_000));
    return new Response(new ReadableStream({
      start(body) { signal?.addEventListener("abort", () => body.error(signal.reason), { once: true }); },
    }));
  }).mockResolvedValueOnce(respond(page("Saved details after retry")));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);

  await act(async () => { await vi.advanceTimersByTimeAsync(29_999); });
  expect(screen.getByRole("status")).toHaveTextContent("Loading saved details");
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(screen.getByRole("alert")).toHaveTextContent(/timed out.*refresh to try again/i);

  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Refresh details" })); });
  expect(screen.getByText("Saved details after retry")).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

test("an HTTP error cancels a stalled body before the next detail read", async () => {
  const cancel = vi.fn();
  const body = new ReadableStream({
    start(stream) { stream.enqueue(new Uint8Array([123])); },
    cancel,
  });
  const fetch = vi.fn()
    .mockResolvedValueOnce(new Response(body, { status: 503 }))
    .mockResolvedValueOnce(respond(page("Saved details after HTTP error")));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);

  expect(await screen.findByRole("alert")).toHaveTextContent("HTTP 503");
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(cancel).toHaveBeenCalledOnce();

  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  expect(await screen.findByText("Saved details after HTTP error")).toBeVisible();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

test("uncollected history differs from a failed query and retry only reads saved items", async () => {
  const fetch = vi.fn().mockRejectedValueOnce(new Error("Read failed"))
    .mockResolvedValueOnce(respond({ ...page(""), availability: "not_collected", messages: [] }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("Read failed");
  expect(screen.queryByText(/history was not collected/)).not.toBeInTheDocument();
  fireEvent.click(screen.getByText("Refresh details"));
  expect(await screen.findByText(/history was not collected/)).toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(fetch).toHaveBeenCalledTimes(2);
});

test("a deadline setup failure ends loading and leaves the detail reader retryable", async () => {
  vi.spyOn(AbortSignal, "timeout").mockImplementationOnce(() => { throw new Error("Could not start read deadline."); });
  const fetch = vi.fn().mockResolvedValue(respond(page("Saved details after retry")));
  vi.stubGlobal("fetch", fetch);
  await act(async () => { render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />); });

  expect(screen.getByRole("alert")).toHaveTextContent("Refresh to try again.");
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  expect(await screen.findByText("Saved details after retry")).toBeVisible();
});

test("detail pagination keeps tool use and result sharing a native item and never bills them again", async () => {
  const tool = { role: "assistant", type: "tool_use", seq: 4, tool_name: "Bash", tool_input: { command: "true" } };
  const fetch = vi.fn().mockResolvedValueOnce(respond({ ...page(""), messages: [tool], next_after_seq: 4, has_more: true }))
    .mockResolvedValueOnce(respond({ ...page(""), messages: [{ role: "tool", type: "tool_result", seq: 5, content: "Command output" }] }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  fireEvent.click(await screen.findByText("More saved items"));
  expect(await screen.findByText("Command output")).toBeInTheDocument();
  expect(screen.getByText("tool_use · Bash")).toBeInTheDocument();
  expect(fetch.mock.calls[1][0]).toContain("after_seq=4");
  expect(useSessionStore.getState().lastAppliedSeq.s).toBe(10);
});

test("a snapshot with no saved reference never fabricates a detail request", () => {
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" />);
  expect(screen.getByText(/No saved reference/)).toBeInTheDocument();
  expect(fetch).not.toHaveBeenCalled();
});

test("a late next page cannot append into a refreshed view of the same helper", async () => {
  let resolveMore!: (response: Response) => void;
  const fetch = vi.fn().mockResolvedValueOnce(respond({ ...page("First body"), has_more: true }))
    .mockImplementationOnce(() => new Promise<Response>((resolve) => { resolveMore = resolve; }))
    .mockResolvedValueOnce(respond(page("Refreshed body")));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  fireEvent.click(await screen.findByText("More saved items"));
  fireEvent.click(screen.getByText("Refresh details"));
  expect(await screen.findByText("Refreshed body")).toBeInTheDocument();
  await act(async () => { resolveMore(respond(page("Old next page", 1, 3))); });
  expect(screen.queryByText("Old next page")).not.toBeInTheDocument();
  expect(screen.queryByText("First body")).not.toBeInTheDocument();
});

test.each(["success", "failure"])("replaces the same-anchor reader on a new window without accepting an old page's %s or finally", async (outcome) => {
  const responses: ((response: Response) => void)[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>(() => new Promise<Response>((resolve) => { responses.push(resolve); }));
  vi.stubGlobal("fetch", fetch);
  const commits: string[] = [];
  render(<NativeView anchorSeq={1} commits={commits} />);
  await act(async () => { responses[0](respond({ ...page("Old first page"), has_more: true })); });
  fireEvent.click(screen.getByRole("button", { name: "More saved items" }));
  expect(responses).toHaveLength(2);
  const oldWindow = useSessionStore.getState().messageWindows.s;
  commits.length = 0;
  act(() => useSessionStore.getState().setMessages("s", [{ role: "assistant", type: "text", seq: 100, content: "Replacement window" }]));
  expect(useSessionStore.getState().messageWindows.s).not.toBe(oldWindow);
  expect(commits[0], "the first replacement-window commit excludes the retired page").not.toContain("Old first page");
  expect(responses).toHaveLength(3);
  expect(fetch.mock.calls[1][1]?.signal?.aborted).toBe(true);
  expect(fetch.mock.calls[2][1]?.signal?.aborted).toBe(false);
  expect(screen.getByRole("status")).toHaveTextContent("Loading saved details");
  await act(async () => {
    responses[1](outcome === "success" ? respond(page("Retired next page", 1, 3)) : new Response("Old page failure", { status: 503 }));
  });
  expect(screen.getByRole("status")).toHaveTextContent("Loading saved details");
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  expect(screen.queryByText("Retired next page")).not.toBeInTheDocument();
  expect(screen.queryByText("Old first page")).not.toBeInTheDocument();
  await act(async () => { responses[2](respond(page("New window first page"))); });
  expect(screen.getByText("New window first page")).toBeVisible();
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
});

test("preserves an in-flight native read and its page across continuous window updates", async () => {
  const first = { role: "assistant" as const, type: "text", seq: 1, content: "Window row 1" };
  useSessionStore.getState().setMessages("s", [first]);
  const original = useSessionStore.getState().messageWindows.s;
  let finish!: (response: Response) => void;
  const fetch = vi.fn(() => new Promise<Response>((resolve) => { finish = resolve; }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  const next = { ...first, seq: 3, content: "Window row 3" };
  act(() => useSessionStore.getState().setMessages("s", [first, next]));
  expect(useSessionStore.getState().messageWindows.s).toBe(original);
  expect(fetch).toHaveBeenCalledTimes(1);
  await act(async () => { finish(respond(page("Still valid saved page"))); });
  const body = screen.getByText("Still valid saved page");
  act(() => useSessionStore.getState().setMessages("s", [first, next, { ...next, seq: 4 }]));
  expect(screen.getByText("Still valid saved page")).toBe(body);
  expect(fetch).toHaveBeenCalledTimes(1);
});

test("a retired page control cannot start a read after a store-window change before React commit", async () => {
  const responses: ((response: Response) => void)[] = [];
  const fetch = vi.fn(() => new Promise<Response>((resolve) => { responses.push(resolve); }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  await act(async () => { responses[0](respond({ ...page("Old page"), has_more: true })); });
  const more = screen.getByRole("button", { name: "More saved items" });
  act(() => {
    useSessionStore.getState().setMessages("s", [{ role: "assistant", type: "text", seq: 100, content: "New window" }]);
    // A controlled delivery through the still-mounted public button, while
    // the store has changed and React's replacement commit is still pending.
    more.click();
    expect(fetch, "an old page cannot begin a GET in the replacement scope").toHaveBeenCalledTimes(1);
  });
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => { responses[1](respond(page("Current window page"))); });
  expect(screen.getByText("Current window page")).toBeVisible();
  expect(screen.queryByText("Old page")).not.toBeInTheDocument();
});

test.each(["reconnect", "refresh"])("%s permanently retires a More control before the successor commit", async (change) => {
  const responses: ((response: Response) => void)[] = [];
  const fetch = vi.fn<typeof globalThis.fetch>(() => new Promise<Response>((resolve) => { responses.push(resolve); }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  await act(async () => { responses[0](respond({ ...page("Previous reader page"), has_more: true })); });
  const more = screen.getByRole("button", { name: "More saved items" });
  act(() => {
    if (change === "reconnect") {
      useSessionStore.getState().setConnected(false);
      useSessionStore.getState().setConnected(true);
    } else screen.getByRole("button", { name: "Refresh details" }).click();
    // Scope fields match their original values, but React has not replaced
    // this retired reader or its public page control yet.
    more.click();
    expect(fetch, "a retired reader cannot restart even when scope fields return to their old values").toHaveBeenCalledTimes(1);
  });
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch.mock.calls[1][0]).not.toContain("after_seq=");
  expect(screen.queryByText("Previous reader page")).not.toBeInTheDocument();
  expect(screen.getByRole("status")).toHaveTextContent("Loading saved details");
  await act(async () => { responses[1](respond({ ...page("Successor reader page", 1, 7), has_more: true })); });
  fireEvent.click(screen.getByRole("button", { name: "More saved items" }));
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(fetch.mock.calls[2][0]).toContain("after_seq=7");
  expect(screen.getByRole("status")).toHaveTextContent("Loading saved details");
  await act(async () => { responses[2](respond(page("Current next page", 1, 8))); });
  expect(screen.getByText("Successor reader page")).toBeVisible();
  expect(screen.getByText("Current next page")).toBeVisible();
  expect(screen.queryByRole("status")).not.toBeInTheDocument();
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});
