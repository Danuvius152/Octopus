import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { StrictMode } from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { VirtuosoMockContext } from "react-virtuoso";
import * as nativeOutput from "../lib/nativeOutput";
import * as steps from "../lib/ordinarySteps";
import * as outcomes from "../lib/turnOutcome";
import { detailBudget } from "./transcriptDetails";
import { deferred } from "../test-support/deferred";
import browserSamples from "../lib/browserProjectionReplay.json";
import agyReads from "../lib/agyReadProjection.json";
import { normalizeMessage, type MessageInput } from "../lib/turnOutcome";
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

function commandPair(seq: number): Message[] {
  const id = `cmd-${seq}`;
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: id,
    native: { thread_id: "root", turn_id: "turn", root_thread_id: "root", root_turn_id: "turn", item_id: id } };
  const command = `echo ${id}`;
  return [{ role: "assistant", type: "tool_use", tool_name: "Bash", seq, runtime_metadata, tool_input: { command } },
    { role: "tool", type: "tool_result", tool_name: "Bash", seq: seq + 1, runtime_metadata,
      content: `preview ${seq}`, is_error: false, body_state: "preview", detail_ref: `/api/sessions/foreground/messages/${seq + 1}`,
      tool_input: { native_item: { type: "commandExecution", command, id, status: "completed", exitCode: 0 } } }];
}

function readTranscript(messages: Message[], get: (url: URL, signal?: AbortSignal | null) => Response | Promise<Response>, strict = false) {
  useSessionStore.setState({ token: "reader", connected: true });
  vi.stubGlobal("fetch", async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), document.baseURI);
    return /\/(messages|native-details)\//.test(url.pathname) ? get(url, init?.signal) : Response.json({ items: [], next_cursor: null });
  });
  applyTranscript("foreground", { messages, oldest_loaded_seq: 1, next_message_seq: messages.at(-1)!.seq! + 1 });
  const chat = <VirtuosoMockContext.Provider value={{ viewportHeight: 800, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>;
  const view = render(strict ? <StrictMode>{chat}</StrictMode> : chat);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  return view;
}

it.each(["step", "group", "hidden", "session"])("aborts a command read and rejects late results on %s departure", async cause => {
  const rows = [...commandPair(1), ...commandPair(3)];
  const pending = deferred<Response>();
  const full = (content: string) => Response.json({ ...rows[1], body_state: "inline", content });
  const get = vi.fn<(url: URL, signal?: AbortSignal | null) => Response | Promise<Response>>()
    .mockReturnValueOnce(pending.promise).mockImplementation(() => full("new body"));
  const view = readTranscript(rows, get);
  const group = () => fireEvent.click(view.getByRole("button", { name: "Ran 2 commands" }));
  const toggle = () => fireEvent.click(view.getAllByRole("button", { name: "Bash" })[0]);
  group();
  await act(async () => { toggle(); });
  const signal = get.mock.calls[0][1];
  if (cause === "step") toggle();
  if (cause === "group") group();
  if (cause === "hidden") act(() => useSessionStore.setState({ mainView: "schedules" }));
  if (cause === "session") act(() => {
    useSessionStore.setState({ activeSessionId: "another" });
    useSessionStore.setState({ activeSessionId: "foreground" });
  });
  expect(signal?.aborted).toBe(true);
  await act(async () => pending.resolve(full("stale body")));
  expect(get).toHaveBeenCalledTimes(1);
  if (cause === "hidden") act(() => useSessionStore.setState({ mainView: "chat" }));
  if (cause === "session") fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  if (cause === "group" || cause === "session") group();
  if (cause === "step" || cause === "session") toggle();
  expect(await view.findByText("new body")).toBeVisible();
  expect(view.queryByText("stale body")).toBeNull();
});

it("restores the opening, patch and settlement of one ACP read under their own references", async () => {
  const saved = agyReads as unknown as MessageInput[];
  const rows = saved.map(normalizeMessage).map((row): Message => {
    if (![1, 7, 8].includes(row.seq!)) return row;
    const preview = { ...row, body_state: "preview" as const, detail_ref: `/api/sessions/foreground/messages/${row.seq}` };
    return row.seq === 7 ? { ...preview, tool_patch: { mode: "update" }, tool_patch_omitted: ["content", "raw_output"] } : preview;
  });
  const get = vi.fn((url: URL) => Response.json(saved[Number(url.pathname.split("/").at(-1)) - 1]));
  const view = readTranscript(rows, get, true);
  const group = () => fireEvent.click(view.getByRole("button", { name: "Read 2" }));
  group();
  expect(get).not.toHaveBeenCalled();
  await act(async () => { fireEvent.click(view.getAllByRole("button", { name: /read_file/ })[0]); });
  expect(view.queryByRole("alert")).toBeNull();
  expect(view.getAllByText(/safe/)[0]).toBeVisible();
  group();
  group();
  expect(view.getAllByText(/safe/)[0]).toBeVisible();
  expect(get.mock.calls.map(([url]) => url.pathname.split("/").at(-1)).sort()).toEqual(["1", "7", "8"]);
});

it("checks omitted fields before normalizing and retaining a tool result", async () => {
  const rows = commandPair(1);
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "cmd-1",
    record: { version: 1 as const, source: { kind: "codex" as const, ...rows[0].runtime_metadata!.native! } } };
  for (const row of rows) row.runtime_metadata = runtime_metadata;
  rows[1].tool_preview_omitted = ["content"];
  const full = { ...rows[1], body_state: "inline", content: "verified reply", tool_preview_omitted: undefined };
  const get = vi.fn(() => Response.json(full)).mockReturnValueOnce(Response.json({ ...full, content: undefined }));
  const view = readTranscript(rows, get);
  const toggle = () => fireEvent.click(view.getByRole("button", { name: /Bash/ }));
  await act(async () => { toggle(); });
  expect(view.getByText(/does not match this call/)).toBeVisible();
  expect(view.getByText("preview 1")).toBeVisible();
  fireEvent.click(view.getByRole("button", { name: "Retry full message" }));
  await view.findByText("verified reply");
  toggle();
  toggle();
  expect(view.getByText("verified reply")).toBeVisible();
  expect(get).toHaveBeenCalledTimes(2);
});

it("restores an expanded command's verified output after group collapse and reconnect without another GET", async () => {
  const rows = [...commandPair(1), ...commandPair(3)];
  const get = vi.fn(() => Response.json({ ...rows[1], body_state: "inline", content: "verified result" }));
  const view = readTranscript(rows, get);
  const group = () => view.getByRole("button", { name: "Ran 2 commands" });
  fireEvent.click(group());
  fireEvent.click(view.getAllByRole("button", { name: "Bash" })[0]);
  expect(await view.findByText("verified result")).toBeVisible();
  fireEvent.click(group());
  expect(view.queryByText("verified result")).toBeNull();
  act(() => {
    useSessionStore.getState().setConnected(false);
    useSessionStore.getState().setConnected(true);
  });
  fireEvent.click(group());
  expect(view.getByText("verified result")).toBeVisible();
  expect(get).toHaveBeenCalledTimes(1);
});

const childMetadata = { request_id: "r", attempt_id: "a", native: {
  thread_id: "child", turn_id: "turn", root_thread_id: "root", root_turn_id: "root-turn" } };
const childRun = { task_id: "child", card_id: "card", name: "Reader", status: "running",
  native_thread_id: "child", native_turn_id: "turn" };
const childCard: Message = { role: "system", type: "native_subagent", seq: 1,
  tool_input: childRun, runtime_metadata: childMetadata };
function childPage(seq: number, content: string, has_more = false, anchor_seq = 1) {
  return Response.json({ anchor_seq, child: { ...childRun, runtime_metadata: childMetadata }, availability: "available",
    messages: [{ role: "assistant", type: "text", runtime_metadata: childMetadata, content, seq }], next_after_seq: seq, has_more });
}

it.each(["reference", "inline", "owner", "token", "service", "account", "window"])(
  "retires command data and reading intent on a batched %s change", async change => {
  const rows = [...commandPair(1), ...commandPair(3)];
  const get = vi.fn(() => Response.json({ ...rows[1], body_state: "inline", content: "old result" }));
  const view = readTranscript(rows, get);
  const group = () => view.getByRole("button", { name: "Ran 2 commands" });
  fireEvent.click(group());
  fireEvent.click(view.getAllByRole("button", { name: "Bash" })[0]);
  await view.findByText("old result");
  fireEvent.click(group());
  act(() => {
    const previous = useSessionStore.getState();
    const messages = [...previous.messages.foreground];
    const row = messages[1];
    messages[1] = change === "inline" ? { ...row, body_state: "inline" } :
      change === "owner" ? { ...row, runtime_metadata: { ...row.runtime_metadata!, attempt_id: "other" } } :
      { ...row, detail_ref: null };
    useSessionStore.setState(change === "token" ? { token: "different login" } :
      change === "account" ? { accountGeneration: previous.accountGeneration + 1 } :
      change === "service" ? { dispatchGeneration: "next" } :
      change === "window" ? { messageWindows: { foreground: Symbol() } } : { messages: { foreground: messages } });
    useSessionStore.setState(previous);
  });
  if (change === "account") fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  fireEvent.click(group());
  expect(view.queryByText("old result")).toBeNull();
  expect(view.getAllByRole("button", { name: "Bash" })[0]).toHaveAttribute("aria-expanded", "false");
  expect(get).toHaveBeenCalledTimes(1);
  get.mockImplementation(() => Response.json({ ...rows[1], body_state: "inline", content: "new result" }));
  fireEvent.click(view.getAllByRole("button", { name: "Bash" })[0]);
  expect(await view.findByText("new result")).toBeVisible();
});

it.each(["entries", "bytes"])("keeps the most recently revisited commands within the %s budget", async limit => {
  const original = { ...detailBudget };
  try {
    if (limit === "entries") detailBudget.entries = 2;
    else detailBudget.bytes = 8000;
    const rows = [...commandPair(1), ...commandPair(3), ...commandPair(5)];
    const get = vi.fn((url: URL) => {
      const seq = Number(url.pathname.split("/").at(-1));
      return Response.json({ ...rows[seq - 1], body_state: "inline", content: `read ${seq} ` + "汉".repeat(1000) });
    });
    const view = readTranscript(rows, get);
    const group = () => fireEvent.click(view.getByRole("button", { name: "Ran 3 commands" }));
    const toggle = (index: number) => fireEvent.click(view.getAllByRole("button", { name: "Bash" })[index]);
    group();
    toggle(0);
    await view.findByText(/^read 2 /);
    toggle(1);
    await view.findByText(/^read 4 /);
    toggle(0);
    toggle(0);
    expect(view.getByText(/^read 2 /)).toBeVisible();
    toggle(2);
    await view.findByText(/^read 6 /);
    group();
    group();
    expect(view.getByText(/^read 2 /)).toBeVisible();
    expect(view.getByText(/^read 6 /)).toBeVisible();
    expect(view.getByText("preview 3")).toBeVisible();
    expect(get).toHaveBeenCalledTimes(3);
    fireEvent.click(view.getByText("Reload full content"));
    expect(await view.findByText(/^read 4 /)).toBeVisible();
    expect(get).toHaveBeenCalledTimes(4);
  } finally { Object.assign(detailBudget, original); }
});

it("keeps a focused step visible without reopening retired details on grouping", async () => {
  const pair = commandPair(1);
  const full = { ...pair[1], body_state: "inline", content: "verified output" };
  const view = readTranscript(pair, () => Response.json(full));
  const heading = view.getByRole("button", { name: "Bash" });
  fireEvent.click(heading);
  await view.findByText("verified output");
  heading.focus();
  const window = useSessionStore.getState().messageWindows.foreground;
  act(() => {
    expect(applyTranscript("foreground", { messages: [pair[0], { ...full, detail_ref: null }, ...commandPair(3)],
      oldest_loaded_seq: 1, next_message_seq: 5 })).toBe(true);
  });
  expect(useSessionStore.getState().messageWindows.foreground).toBe(window);
  expect(view.getByRole("button", { name: "Ran 2 commands" })).toHaveAttribute("aria-expanded", "true");
  expect(heading).toHaveFocus();
  expect(heading).toHaveAttribute("aria-expanded", "false");
  expect(view.queryByText("verified output")).toBeNull();
});

it("does not carry a focused step into a new service's longer group during hydration", async () => {
  const rows = [...commandPair(1), ...commandPair(3)];
  const get = vi.fn(() => Response.json({ ...rows[1], body_state: "inline", content: "Unexpected read" }));
  const view = readTranscript(rows, get);
  fireEvent.click(view.getByRole("button", { name: "Ran 2 commands" }));
  view.getAllByRole("button", { name: "Bash" })[0].focus();
  const window = useSessionStore.getState().messageWindows.foreground;
  await act(async () => {
    expect(applySessionSnapshot("foreground", { messages: [...rows, ...commandPair(5)],
      oldest_loaded_seq: 1, next_message_seq: 7, dispatch_state: { generation: "replacement-service", revision: 0,
        paused: false, active_request_id: null, active_operation: null, items: [] }, active_attempt: null,
      subagents: [] })).not.toBeNull();
  });
  expect(useSessionStore.getState().messageWindows.foreground).toBe(window);
  expect(view.getByRole("button", { name: "Ran 3 commands" })).toHaveAttribute("aria-expanded", "false");
  expect(get).not.toHaveBeenCalled();
});

it("retires an open helper log even when a service change is batched with its return", async () => {
  const pending = deferred<Response>();
  const get = vi.fn<(url: URL, signal?: AbortSignal | null) => Response | Promise<Response>>()
    .mockReturnValueOnce(pending.promise).mockImplementation(() => childPage(3, "new log"));
  const view = readTranscript([childCard], get);
  const card = () => view.getByRole("button", { name: /Reader/ });
  fireEvent.click(card());
  fireEvent.click(view.getByText("View saved log"));
  await vi.waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  const service = useSessionStore.getState().dispatchGeneration;
  act(() => {
    useSessionStore.setState({ dispatchGeneration: "other-service" });
    useSessionStore.setState({ dispatchGeneration: service });
  });
  expect(get.mock.calls[0][1]?.aborted).toBe(true);
  await act(async () => pending.resolve(childPage(2, "old log")));
  expect(card()).toHaveAttribute("aria-expanded", "false");
  fireEvent.click(card());
  expect(view.queryByText("old log")).toBeNull();
  expect(get).toHaveBeenCalledTimes(1);
  fireEvent.click(view.getByText("View saved log"));
  expect(await view.findByText("new log")).toBeVisible();
});

it("retires the actual pending history reference when an older preferred anchor is revoked", async () => {
  const pending = deferred<Response>();
  const get = vi.fn((url: URL, _signal?: AbortSignal | null) => url.pathname.endsWith("/0") ? pending.promise : childPage(3, "new read"));
  const view = readTranscript([childCard], get);
  fireEvent.click(view.getByRole("button", { name: /Reader/ }));
  const state = useSessionStore.getState();
  const earlier = { ...childCard, seq: 0 };
  act(() => {
    state.prependMessages("foreground", [earlier], 0, false, { window: state.messageWindows.foreground, beforeSeq: 1 });
  });
  fireEvent.click(view.getByText("View saved log"));
  await vi.waitFor(() => expect(get).toHaveBeenCalledTimes(1));
  expect(get.mock.calls[0][0].pathname).toMatch(/native-details\/0$/);
  act(() => {
    applyTranscript("foreground", { messages: [{ ...earlier, identity_unavailable: true }, childCard],
      oldest_loaded_seq: 0, next_message_seq: 2 });
  });
  expect(get.mock.calls[0][1]?.aborted).toBe(true);
  await act(async () => { pending.resolve(childPage(2, "late data", false, 0)); });
  expect(get).toHaveBeenCalledTimes(1);
  expect(view.queryByText("late data")).toBeNull();
  fireEvent.click(view.getByText("View saved log"));
  expect(await view.findByText("new read")).toBeVisible();
});

it.each(["summary", "hidden"])("evicts oversized helper history as a whole after %s and reloads from the first page on request", async mode => {
  const bytes = detailBudget.bytes;
  try {
    detailBudget.bytes = 1800;
    const get = vi.fn(() => childPage(2, "new first")).mockReturnValueOnce(childPage(2, "old first", true))
      .mockReturnValueOnce(childPage(3, "large " + "汉".repeat(650)));
    const view = readTranscript([childCard], get);
    fireEvent.click(view.getByRole("button", { name: /Reader/ }));
    fireEvent.click(view.getByText("View saved log"));
    fireEvent.click(await view.findByText("More saved items"));
    expect(await view.findByText(/^large /)).toBeVisible();
    expect(view.getByText("old first")).toBeVisible();
    if (mode === "hidden") {
      act(() => useSessionStore.setState({ mainView: "schedules" }));
      await act(async () => { useSessionStore.setState({ mainView: "chat" }); });
    } else fireEvent.click(view.getByText("Back to summary"));
    expect(get).toHaveBeenCalledTimes(2);
    fireEvent.click(view.getByText("Reload saved log"));
    expect(await view.findByText("new first")).toBeVisible();
    expect(view.queryByText("old first")).toBeNull();
    expect(get).toHaveBeenCalledTimes(3);
  } finally { detailBudget.bytes = bytes; }
});

it("restores a child page's verified earlier tool fields without repeating context requests", async () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "child", root_session_id: "root" },
    work: { card_id: "card" },
  } };
  const child = { task_id: "child", card_id: "card", name: "Reader", status: "running" };
  const call = { ...runtime_metadata, tool_call_id: "call" };
  const opening = { role: "assistant", type: "tool_use", seq: 2, tool_name: "Read", runtime_metadata: call };
  const result = { role: "tool", type: "tool_result", seq: 3, content: "Saved child result", runtime_metadata: call };
  const patch = { role: "tool", type: "tool_patch", seq: 52, runtime_metadata: call,
    content: { mode: "update", raw_input: { path: "/new-read" } } };
  const page = { anchor_seq: 1, child: { ...child, runtime_metadata }, availability: "available" };
  const get = vi.fn<(url: URL) => Response>()
    .mockReturnValueOnce(Response.json({ ...page, next_after_seq: 51, has_more: true,
      messages: [{ role: "assistant", type: "text", seq: 51, content: "First page", runtime_metadata }] }))
    .mockReturnValueOnce(Response.json({ ...page, next_after_seq: 52, has_more: false,
      messages: [{ ...patch, tool_context_deferred: true }] }))
    .mockImplementation(() => Response.json({ message: patch, predecessors: [opening, result], references: [] }));
  const view = readTranscript([{ ...childCard, runtime_metadata, tool_input: child }], get);
  fireEvent.click(view.getByRole("button", { name: /Reader/ }));
  fireEvent.click(view.getByText("View saved log"));
  fireEvent.click(await view.findByText("More saved items"));
  expect(await view.findByText("Saved child result")).toBeVisible();
  fireEvent.click(view.getByText("Back to summary"));
  fireEvent.click(view.getByText("View saved log"));
  expect(get.mock.calls.map(([url]) => url.pathname)).toEqual([
    "/api/sessions/foreground/native-details/1", "/api/sessions/foreground/native-details/1",
    "/api/sessions/foreground/messages/52/tool-context",
  ]);
  expect(view.getByText(/new-read/)).toBeVisible();
  expect(view.getByText("Saved child result")).toBeVisible();
});

it("starts a single saved log read under StrictMode", async () => {
  const get = vi.fn(() => childPage(2, "confirmed log"));
  const view = readTranscript([childCard], get, true);
  fireEvent.click(view.getByRole("button", { name: /Reader/ }));
  fireEvent.click(view.getByText("View saved log"));
  expect(await view.findByText("confirmed log")).toBeVisible();
  expect(get).toHaveBeenCalledTimes(1);
});

it("does not resume an open log during a hidden chat's reconnect", async () => {
  const get = vi.fn<(url: URL) => Response>()
    .mockReturnValueOnce(childPage(2, "old log", true)).mockReturnValueOnce(childPage(3, "old second"))
    .mockReturnValueOnce(childPage(2, "new first", true)).mockReturnValueOnce(childPage(5, "received offline"));
  const view = readTranscript([childCard], get);
  fireEvent.click(view.getByRole("button", { name: /Reader/ }));
  fireEvent.click(view.getByText("View saved log"));
  await view.findByText("old log");
  fireEvent.click(view.getByText("More saved items"));
  await view.findByText("old second");
  act(() => useSessionStore.setState({ mainView: "schedules" }));
  act(() => {
    const state = useSessionStore.getState();
    state.prependMessages("foreground", [{ ...childCard, seq: 0 }], 0, false,
      { window: state.messageWindows.foreground, beforeSeq: 1 });
    useSessionStore.getState().setConnected(false);
    useSessionStore.getState().setConnected(true);
  });
  expect(get).toHaveBeenCalledTimes(2);
  act(() => useSessionStore.setState({ mainView: "chat" }));
  expect(await view.findByText("received offline")).toBeVisible();
  expect(view.queryByText("old log")).toBeNull();
  expect(get.mock.calls.every(([url]) => url.pathname.endsWith("/native-details/1"))).toBe(true);
  expect(get.mock.calls.map(([url]) => url.searchParams.get("after_seq"))).toEqual([null, "2", null, "2"]);
});

it("rejects a saved log cursor past the delivered page and retries from the last verified item", async () => {
  const invalid = await childPage(3, "unverified", true).json();
  const get = vi.fn<(url: URL) => Response>().mockReturnValueOnce(childPage(2, "first item", true))
    .mockReturnValueOnce(Response.json({ ...invalid, next_after_seq: 5 })).mockReturnValueOnce(childPage(3, "next item"));
  const view = readTranscript([childCard], get);
  fireEvent.click(view.getByRole("button", { name: /Reader/ }));
  fireEvent.click(view.getByText("View saved log"));
  await act(async () => { fireEvent.click(await view.findByText("More saved items")); });
  expect(view.queryByText("unverified")).toBeNull();
  expect(view.getByRole("alert")).toHaveTextContent("Invalid saved details page");
  fireEvent.click(view.getByText("Back to summary"));
  fireEvent.click(view.getByText("View saved log"));
  expect(view.getByText("first item")).toBeVisible();
  fireEvent.click(view.getByText("More saved items"));
  expect(await view.findByText("next item")).toBeVisible();
  expect(get.mock.calls.map(([url]) => url.searchParams.get("after_seq"))).toEqual([null, "2", "2"]);
});

it("reuses contiguous helper pages and their cursor, then rechecks only on demand after a disconnect", async () => {
  const get = vi.fn<(url: URL) => Response>()
    .mockReturnValueOnce(childPage(2, "saved first", true)).mockReturnValueOnce(childPage(3, "saved second", true))
    .mockReturnValueOnce(childPage(4, "saved third")).mockReturnValueOnce(childPage(5, "received offline"));
  const view = readTranscript([childCard], get);
  const card = () => view.getByRole("button", { name: /Reader/ });
  const log = () => fireEvent.click(view.getByText("View saved log"));
  fireEvent.click(card());
  expect(get).not.toHaveBeenCalled();
  log();
  fireEvent.click(await view.findByText("More saved items"));
  await view.findByText("saved second");
  fireEvent.click(card());
  fireEvent.click(card());
  log();
  expect(get).toHaveBeenCalledTimes(2);
  expect(view.getByText("saved first")).toBeVisible();
  expect(view.getByText("saved second")).toBeVisible();
  fireEvent.click(view.getByText("More saved items"));
  await view.findByText("saved third");
  expect(get.mock.calls[2][0].searchParams.get("after_seq")).toBe("3");
  fireEvent.click(view.getByText("Back to summary"));
  act(() => {
    useSessionStore.getState().setConnected(false);
    useSessionStore.getState().setConnected(true);
  });
  expect(get).toHaveBeenCalledTimes(3);
  log();
  expect(view.queryByText("saved third")).toBeNull();
  expect(await view.findByText("received offline")).toBeVisible();
  expect(get.mock.calls[3][0].searchParams.has("after_seq")).toBe(false);
});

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
  expect(toggle).toHaveAccessibleName(/^Explore\s*Reading files\s*Completed$/);
  expect(view.getByText("Found it")).toBeVisible();
  fireEvent.click(toggle);
  expect(view.container.querySelector(".subagent-detail")?.textContent).toMatch(/Answer.*Found it.*Opened notes.*brief.*Check the notes/);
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
    status: "failed", description: "Retained task", prompt: "", summary: "Unverified answer", steps: [], runtime_metadata: identity };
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
  expect(view.queryByText("Unverified answer")).toBeNull();
  const reading = helper.closest(".subagent-card")!.querySelector(".subagent-prompt")!.firstChild!;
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
    expect(view.getByText("Dispatch failed")).toBeVisible();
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
  fireEvent.click(view.getByRole("button", { name: /Earlier worker/ }));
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
  expect(button).toHaveAttribute("aria-expanded", "false");
  fireEvent.click(button);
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
  const initial = view.getByRole("button", { name: /Sub-agent/ });
  fireEvent.click(initial);
  expect(view.getByText("Agent path")).toBeVisible();
  expect(Object.values(useSessionStore.getState().subagents[session_id])).toMatchObject([
    { agent_path: "/root/helper", status_seq: 1 },
  ]);
  expect(view.queryByText("/root/stale")).toBeNull();
  expect(view.getByText("/root/helper")).toBeVisible();
  act(() => { handleWsMessage({ ...event, seq: 2 }); });
  expect(helper()).toHaveTextContent("Audit docs");
  expect(view.container.querySelector(".subagent-prompt")).toHaveTextContent("Audit docs");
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
  expect(helper()).toHaveAttribute("aria-expanded", "false");
  fireEvent.click(helper());
  expect(view.getByText("/root/helper")).toBeVisible();
  expect(helper()).not.toHaveTextContent("Audit docs");
  expect(view.queryByText("Original task")).toBeNull();
  expect(view.getByRole("listitem")).toHaveTextContent("Commentary");
  const opener = (parent: string, prompt = "Audit docs"): Message => ({ role: "assistant", type: "tool_use", tool_name: "spawnAgent", seq: 0,
    runtime_metadata: { ...runtime_metadata, native: { ...runtime_metadata.native, thread_id: parent,
      turn_id: "root-turn", item_id: "spawn" } },
    tool_input: { threadId: parent, turnId: "root-turn", item: { id: "spawn", type: "collabAgentToolCall",
      tool: "spawnAgent", receiverThreadIds: ["child"], senderThreadId: parent, prompt } } });
  reload([opener("other"), ...saved]);
  expect(helper()).toHaveAttribute("aria-expanded", "false");
  fireEvent.click(helper());
  expect(view.queryByText("Audit docs")).toBeNull();
  reload([opener("root"), ...saved]);
  expect(helper()).toHaveTextContent("Audit docs");
  expect(view.container.querySelector(".subagent-prompt")).toHaveTextContent("Audit docs");
  expect(view.getByRole("listitem")).toHaveTextContent("Commentary");
  for (const prompt of ["Check password abc123", "curl -u demo:abc123 https://example.test/"]) {
    reload([opener("root", prompt), ...saved]);
    expect(helper()).not.toHaveTextContent("abc123");
    expect(view.container.querySelector(".subagent-prompt")).toHaveTextContent(prompt);
  }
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
  const helper = view.getByRole("button", { name: resultInitiallyVisible || hasSnapshot ? /Paged helper/ : /Sub-agent/ });
  fireEvent.click(helper);
  if (readingDetails) fireEvent.click(view.getByText("View saved log"));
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
    if (!readingDetails) {
      expect(helper.closest(".subagent-card")?.querySelector(".subagent-prompt")).toHaveTextContent("Inspect logs…");
      expect(view.getByText("Parent call: returned · Child work: running")).toBeVisible();
    }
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
    const observed = view.getByRole("button", { name: /Sub-agent.*Unconfirmed/ });
    expect(observed.closest<HTMLElement>("[data-message-key]")?.dataset.messageKey).toBe(mount);
    expect(observed).toBe(helper);
    expect(helper).toHaveAttribute("aria-expanded", "true");
    expect(selection.anchorNode).toBe(reading);
    expect(selection.toString()).toBe("Selected");
    act(() => snapshot([{ ...run, status: "completed" }], 3));
    expect(view.getByRole("button", { name: /Cached helper.*Completed/ })).toBe(helper);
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
  const dispatch = view.getByRole("button", { name: /Unconfirmed helper.*Dispatch failed/ });
  fireEvent.click(dispatch);
  expect(view.queryByText(/saved reference|saved log|ACP child/i)).toBeNull();
  expect(view.getByText(/Spawn reported failure/)).toBeVisible();
});

it("opens the short list before revealing inputs and outputs, with failures and questions outside it", () => {
  const messages: Message[] = Array.from({ length: 6 }, (_, index): Message[] => {
    const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: String(index),
      record: { version: 1 as const, source: { kind: "claude" as const, session_id: "root" } } };
    return [
      { seq: index * 2, role: "assistant", type: "tool_use", tool_name: "Read", runtime_metadata,
        tool_input: { file_path: `file-${index}.ts` } },
      { seq: index * 2 + 1, role: "tool", type: "tool_result", runtime_metadata, is_error: index === 5,
        content: `output ${index}` },
    ];
  }).flat();
  const question = { question_id: "q", request_id: "r", attempt_id: "a", message_seq: 12,
    questions: [{ question: "Continue?", options: [{ label: "Yes" }] }] };
  messages.push({ role: "assistant", type: "question_request", seq: 12, tool_use_id: "q", tool_input: question });
  useSessionStore.setState(state => ({ sessions: state.sessions.map(s => ({ ...s, backend: "claude-code" })) }));
  applyTranscript("foreground", { messages, oldest_loaded_seq: 0, next_message_seq: 13 });
  useSessionStore.setState({ pendingQuestions: { foreground: [question] } });
  const view = render(<VirtuosoMockContext.Provider value={{ viewportHeight: 1400, itemHeight: 80 }}>
    <ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
      connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>);
  fireEvent.click(view.getByRole("button", { name: "Browse loaded content" }));
  expect(view.getByText("Continue?")).toBeVisible();
  expect(view.getByRole("button", { name: /Read.*Failed/ })).toBeVisible();
  expect(view.getByText("output 5")).toBeVisible();
  const toggle = view.getByRole("button", { name: "Read 5" });
  expect(view.queryByText("file-0.ts")).toBeNull();
  fireEvent.click(toggle);
  expect(view.getAllByRole("button", { name: /^Read file/ }).slice(0, 5).map(b => b.textContent))
    .toEqual([0, 1, 2, 3, 4].map(i => expect.stringContaining(`file-${i}.ts`)));
  expect(view.queryByText("output 2")).toBeNull();
  const member = view.getByRole("button", { name: "Read file-2.ts" });
  fireEvent.click(member);
  expect(view.getByText("output 2")).toBeVisible();
  expect(view.queryByText("Result")).toBeNull();
  member.focus();
  fireEvent.click(toggle);
  expect(toggle).toHaveFocus();
  fireEvent.click(view.getByRole("radio", { name: "Yes" }));
  expect(view.getByRole("button", { name: "Submit" })).toBeEnabled();
  fireEvent.click(toggle);
  expect(view.getByText("output 2")).toBeVisible();
  const service = useSessionStore.getState().dispatchGeneration;
  act(() => useSessionStore.setState({ dispatchGeneration: "another-service" }));
  expect(view.getByRole("button", { name: "Read 5" })).toHaveAttribute("aria-expanded", "false");
  fireEvent.click(view.getByRole("button", { name: "Read 5" }));
  expect(view.queryByText("output 2")).toBeNull();
  act(() => useSessionStore.setState({ dispatchGeneration: service }));
});

it("updates a saved form reply when paging reveals its prompt and skips unrelated appends", async () => {
  const present = vi.spyOn(outcomes, "presentOutcome");
  const reply = { method: "elicitation/create", connection_generation: "generation", delivery: "drained",
    protocol_action: "cancel", rpc_key: "b", local_choice: "accept", question_id: "form", reason: "parent_stopped" };
  const view = readTranscript([{ role: "system", type: "result", seq: 1,
    outcome: { operation: "message", status: "interrupted", recovery: {} },
    tool_input: { native_response_evidence: { version: 1, current: [reply] } } }], vi.fn());
  const replies = await view.findByRole("list", { name: "Antigravity form replies" });
  expect(replies).toHaveTextContent("Antigravity form");
  const store = useSessionStore.getState();
  act(() => {
    store.prependMessages("foreground", [{ role: "assistant", type: "question_request", seq: 0, tool_use_id: "form",
      tool_input: { form: { version: 1, message: "Choose a colour", source: { scope: "root", label: "Antigravity" },
        requested_schema: { type: "object", properties: { blue: { type: "boolean" } } } } } }],
    0, false, { window: store.messageWindows.foreground, beforeSeq: 1 });
  });
  expect(replies).toHaveTextContent("Choose a colour");
  expect(present).toHaveBeenCalled();
  present.mockClear();
  act(() => store.addMessage("foreground", { role: "assistant", type: "text", content: "Next answer", seq: 2 }));
  expect(view.getByText("Next answer")).toBeVisible();
  expect(replies).toHaveTextContent("Choose a colour");
  expect(present).not.toHaveBeenCalled();
});

it("does no extra foreground projection for background work or unchanged active request identity", () => {
  const group = vi.spyOn(steps, "groupOrdinarySteps");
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
  expect(group).toHaveBeenCalled();
  group.mockClear();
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
  expect(group).not.toHaveBeenCalled();
  act(() => useSessionStore.getState().addMessage("foreground", {
    role: "assistant", type: "text", content: "New foreground answer", seq: 1,
  }));
  expect(project).toHaveBeenCalledTimes(1);
  expect(view.getByText("New foreground answer")).toBeVisible();
  group.mockClear();
  project.mockClear();
  const store = useSessionStore.getState();
  const identity = { request_id: "current-request", attempt_id: "attempt" };
  act(() => store.setActiveAttempt("foreground", identity));
  act(() => store.appendStreamingText("background", "Hidden background delta"));
  expect(view.queryByText("Hidden background delta")).toBeNull();
  act(() => store.appendStreamingText("foreground", "Visible foreground delta", identity));
  expect(view.getByTestId("streaming-text")).toHaveTextContent("Visible foreground delta");
  expect(group).not.toHaveBeenCalled();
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
