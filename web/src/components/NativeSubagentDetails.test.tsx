import { useLayoutEffect, useRef } from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import { NativeSubagentDetails } from "./NativeSubagentDetails";
import { NativeSubagentCard } from "./SubagentCard";
import { useSessionStore } from "../stores/sessionStore";
import { handleWsMessage } from "../hooks/useWebSocket";
import { applyTranscript } from "../lib/transcript";
import { nativeWorkKey } from "../lib/nativeOutput";
import { deferred } from "../test-support/deferred";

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

test("losing a saved reference requires a new request to view the same work's log", async () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", native: {
    thread_id: "child", turn_id: "turn", root_thread_id: "root", root_turn_id: "root-turn" } };
  const card = { role: "system", type: "native_subagent", seq: 1, runtime_metadata,
    tool_input: { native_thread_id: "child", native_turn_id: "turn", task_id: "child", card_id: "card",
      status: "running", name: "Reader", summary: "Current progress" } } as const;
  const publish = (identity_unavailable: boolean) =>
    useSessionStore.setState({ messages: { s: [{ ...card, identity_unavailable }] } });
  const pending = deferred<Response>();
  const get = vi.fn((_url: string, _init: RequestInit) => pending.promise);
  vi.stubGlobal("fetch", get);
  publish(false);
  render(<NativeSubagentCard sessionId="s" row={card} />);
  fireEvent.click(screen.getByRole("button", { name: /Reader/ }));
  expect(get).not.toHaveBeenCalled();
  fireEvent.click(screen.getByText("View saved log"));
  expect(screen.getByText("Back to summary")).toBeVisible();
  act(() => publish(true));
  expect(get.mock.calls[0][1].signal?.aborted).toBe(true);
  expect(screen.getByText(/No saved reference/)).toBeVisible();
  act(() => publish(false));
  await act(async () => pending.resolve(respond(page("Old log"))));
  expect(screen.queryByText("Old log")).toBeNull();
  expect(screen.getByText("Current progress")).toBeVisible();
  expect(screen.getByText("View saved log")).toBeVisible();
  expect(get).toHaveBeenCalledTimes(1);
});

// A layout-time snapshot of the public reader catches stale content before
// passive effects can hide it. No reader internals are exposed to the test.
function NativeView({ anchorSeq, commits }: { anchorSeq: number; commits: string[] }) {
  useSessionStore((state) => state.messageWindows.s);
  const element = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => { commits.push(element.current!.textContent ?? ""); });
  return <div ref={element}><NativeSubagentDetails sessionId="s" anchorSeq={anchorSeq} /></div>;
}

test("reconnect between render and subscription loads details and keeps a 503 retry usable", async () => {
  useSessionStore.getState().setConnected(false);
  const fetch = vi.fn().mockResolvedValueOnce(new Response(null, { status: 503 }))
    .mockResolvedValueOnce(respond(page("Saved after retry")));
  vi.stubGlobal("fetch", fetch);
  function Reconnect() {
    useLayoutEffect(() => { useSessionStore.getState().setConnected(true); }, []);
    return <NativeSubagentDetails sessionId="s" anchorSeq={1} />;
  }
  await act(async () => { render(<Reconnect />); });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(screen.getByRole("alert")).toHaveTextContent("503");
  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  expect(await screen.findByText("Saved after retry")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(2);
});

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

test("a child edit reads only the current diff and replays a later page clearing it", async () => {
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "tool", record: {
    version: 1, source: { kind: "acp", session_id: "child", root_session_id: "root" }, work: { card_id: "helper" },
  } };
  const saved = page("", 1, 5);
  const base = { ...saved, child: { ...saved.child, runtime_metadata: { request_id: "r", attempt_id: "a", record: runtime_metadata.record } } };
  const patch = { role: "tool", type: "tool_patch", runtime_metadata, content: { mode: "update" } };
  const fetch = vi.fn().mockResolvedValueOnce(respond({ ...base, has_more: true, messages: [
    { type: "tool_use", role: "assistant", seq: 2, tool_name: "write_file", runtime_metadata },
    { ...patch, seq: 3, body_state: "preview", detail_ref: "/api/sessions/s/messages/3", tool_patch_omitted: ["raw_input"] },
    { ...patch, seq: 4, body_state: "preview", detail_ref: "/api/sessions/s/messages/4", tool_patch_omitted: ["content"] },
    { role: "tool", type: "tool_result", seq: 5, runtime_metadata, content: "", tool_input: { acp_output: "content" } },
  ] })).mockResolvedValueOnce(respond({ ...patch, seq: 4, content: { mode: "update", content: [
    { type: "diff", path: "/saved", oldText: "original", newText: "edited" },
  ] } })).mockResolvedValueOnce(respond({ ...base, next_after_seq: 6,
    messages: [{ ...patch, seq: 6, content: { mode: "update", content: [] } }] }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  fireEvent.click(await screen.findByRole("button", { name: /^Result/ }));
  expect(await screen.findByText("+ edited")).toBeVisible();
  expect(fetch.mock.calls.slice(1).map(([url]) => url)).toEqual(["/api/sessions/s/messages/4?view=browser"]);
  fireEvent.click(screen.getByRole("button", { name: "More saved items" }));
  expect(await screen.findByText("Tool reported empty output.")).toBeVisible();
  expect(screen.queryByText("+ edited")).toBeNull();
});

test("a paged ACP tool shows complementary output once in saved helper details", async () => {
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "tool", record: {
    version: 1, source: { kind: "acp", session_id: "child", root_session_id: "root" }, work: { card_id: "helper" },
  } };
  const opening = { role: "assistant", type: "tool_use", seq: 2, runtime_metadata, tool_name: "Read" };
  const patch = { role: "tool", type: "tool_patch", seq: 3, runtime_metadata, content: {
    mode: "update", raw_output: "Saved read output", content: [{ type: "content",
      content: { type: "resource_link", uri: "file:///once.txt" } }],
  } };
  const result = { role: "tool", type: "tool_result", seq: 4, runtime_metadata, content: "",
    tool_input: { acp_output: "raw_output" }, tool_context: [opening, patch] };
  const saved = page("", 1, 4);
  vi.stubGlobal("fetch", vi.fn(async () => respond({ ...saved,
    child: { ...saved.child, runtime_metadata: { request_id: "r", attempt_id: "a", record: runtime_metadata.record } },
    messages: [result],
  })));
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  fireEvent.click(await screen.findByRole("button", { name: /Result.*Saved read output/ }));
  expect(await screen.findByText(/Saved read output/)).toBeVisible();
  expect(screen.getByRole("region", { name: "Saved helper details" })).toHaveTextContent("file:///once.txt");
  expect(screen.getAllByText(/file:\/\/\/once\.txt/)).toHaveLength(1);
});

test.each([true, false])("orders a saved terminal and a concurrent App Server event by status seq (newer page %s)", async (newerPage) => {
  const metadata = { request_id: "r", attempt_id: "a", native: {
    thread_id: "child", turn_id: "turn", root_thread_id: "root", root_turn_id: "root-turn",
  } };
  const saved = page("Collected work");
  const card = { ...saved.child, card_id: "card", runtime_metadata: metadata };
  const request = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(() => request.promise));
  useSessionStore.getState().setMessages("s", [{ role: "system", type: "native_subagent", seq: 1,
    runtime_metadata: metadata, tool_input: card }]);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} requireNativeReference
    owner={nativeWorkKey(metadata, "child", "turn")} />);
  expect(screen.getByRole("status")).toBeVisible();
  const completed = { ...card, status: "completed", stop_reason: null };
  act(() => handleWsMessage({ type: "subagent", session_id: "s", seq: newerPage ? 11 : 12, ...(newerPage ? card : completed) }));
  await act(async () => request.resolve(respond({ ...saved,
    child: { ...(newerPage ? completed : card), status_seq: newerPage ? 12 : 11 } })));
  expect(screen.getByText("Observed helper state: completed")).toBeVisible();
  expect(screen.getByText("Collected work")).toBeVisible();
});

test("an open App Server detail follows a corrected terminal only for its original turn", async () => {
  const metadata = { request_id: "r", attempt_id: "a", native: {
    thread_id: "child", turn_id: "turn", root_thread_id: "root", root_turn_id: "root-turn",
  } };
  const saved = page("Saved work");
  const child = { ...saved.child, card_id: "original", runtime_metadata: metadata };
  const fetch = vi.fn(async () => respond({ ...saved, child }));
  vi.stubGlobal("fetch", fetch);
  useSessionStore.getState().setMessages("s", [{ role: "system", type: "native_subagent", seq: 1,
    runtime_metadata: metadata, tool_input: child }]);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} requireNativeReference
    owner={nativeWorkKey(metadata, "child", "turn")} />);
  expect(await screen.findByText("Observed helper state: interrupted (parent_done)")).toBeVisible();
  const update = { type: "subagent", session_id: "s", ...child, status: "completed", stop_reason: null };
  act(() => handleWsMessage({ ...update, seq: 11, native_turn_id: "next", runtime_metadata: {
    ...metadata, native: { ...metadata.native, turn_id: "next" } } }));
  expect(screen.getByText("Observed helper state: interrupted (parent_done)")).toBeVisible();
  act(() => handleWsMessage({ ...update, seq: 12 }));
  expect(screen.getByText("Observed helper state: completed")).toBeVisible();
  expect(screen.getByText("Detail coverage: saved records")).toBeVisible();
  expect(screen.getByText("Saved work")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(1);
});

test("saved details render separately from the main transcript and leave its high water alone", async () => {
  const fetch = vi.fn().mockResolvedValue(respond(page("Saved partial")));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  expect(await screen.findByText("Saved partial")).toBeInTheDocument();
  expect(screen.getByText("Detail coverage: saved records")).toBeInTheDocument();
  expect(fetch.mock.calls[0][0]).toContain("/api/sessions/s/native-details/1");
  expect(useSessionStore.getState().messages).toEqual({});
  expect(useSessionStore.getState().lastAppliedSeq.s).toBe(10);
});

test("rejects the first detail response when the anchor matches but the work belongs to another attempt", async () => {
  const record = { version: 1 as const, source: { kind: "acp" as const, session_id: "child", root_session_id: "root" },
    work: { card_id: "reused-card" } };
  const metadata = { request_id: "request", attempt_id: "current", record };
  const saved = page("Other attempt's detail");
  vi.stubGlobal("fetch", vi.fn(async () => respond({ ...saved,
    child: { ...saved.child, runtime_metadata: { ...metadata, attempt_id: "earlier" } } })));
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} owner={nativeWorkKey(metadata)} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("Details belong to a different task.");
  expect(screen.queryByText("Other attempt's detail")).not.toBeInTheDocument();
});

test.each(["refresh", "reference lost its identity"])("selects the new same-work reference on %s", async (change) => {
  const identity = { request_id: "request", attempt_id: "attempt", native: {
    thread_id: "child", turn_id: "turn", root_thread_id: "root", root_turn_id: "root-turn",
  } };
  const owner = nativeWorkKey(identity, "child", "turn");
  const reference = { role: "assistant" as const, type: "text", content: "Child answer", seq: 1, runtime_metadata: identity };
  const next = { ...reference, seq: 7 };
  useSessionStore.getState().setMessages("s", [reference, next]);
  const reads: number[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const anchor = Number(new URL(String(input), document.baseURI).pathname.split("/").at(-1));
    reads.push(anchor);
    const saved = page(`Detail from ${anchor}`, anchor);
    return respond({ ...saved, child: { ...saved.child, runtime_metadata: identity } });
  }));
  const view = render(<NativeSubagentDetails sessionId="s" anchorSeq={1} owner={owner} requireNativeReference />);
  const original = await screen.findByText("Detail from 1");
  view.rerender(<NativeSubagentDetails sessionId="s" anchorSeq={7} owner={owner} requireNativeReference />);
  expect(screen.getByText("Detail from 1")).toBe(original);
  expect(reads).toEqual([1]);
  if (change === "refresh") {
    fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  } else {
    act(() => useSessionStore.getState().setMessages("s", [{ ...reference, runtime_metadata: undefined,
      identity_unavailable: true }, next]));
  }
  expect(screen.queryByText("Detail from 1")).not.toBeInTheDocument();
  expect(await screen.findByText("Detail from 7")).toBeVisible();
  expect(reads).toEqual([1, 7]);
});

test("reconnect keeps a selected live addition while waiting for its saved page", async () => {
  const identity = { request_id: "r", attempt_id: "a", native: {
    thread_id: "child", turn_id: "turn", root_thread_id: "root", root_turn_id: "root-turn",
  } };
  const row = { role: "assistant" as const, type: "text", seq: 11, content: "New detail", runtime_metadata: identity };
  useSessionStore.setState({ messages: { s: [{ ...row, seq: 1, content: "Anchor" }] } });
  const body = page("Saved");
  const data = { ...body, child: { ...body.child, runtime_metadata: identity } };
  const current = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(respond(data)).mockReturnValueOnce(current.promise));
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} owner={nativeWorkKey(identity, "child", "turn")} requireNativeReference />);
  await screen.findByText("Saved");
  act(() => { useSessionStore.getState().addMessage("s", row); });
  const selected = screen.getByText("New detail").firstChild!;
  document.getSelection()!.setBaseAndExtent(selected, 0, selected, 3);
  act(() => {
    useSessionStore.getState().setConnected(false);
    useSessionStore.getState().setConnected(true);
  });
  expect(selected.isConnected).toBe(true);
  await act(async () => current.resolve(respond({ ...data, messages: [...data.messages, row], next_after_seq: 11 })));
  expect(screen.getByText("New detail").firstChild).toBe(selected);
  expect(document.getSelection()?.toString()).toBe("New");
});

test("a live settlement paired above a later row remains expanded across a shorter reconnect page", async () => {
  const identity = { request_id: "r", attempt_id: "a", native: {
    thread_id: "child", turn_id: "turn", root_thread_id: "root", root_turn_id: "root-turn",
  } };
  const runtime_metadata = { ...identity, tool_call_id: "read", native: { ...identity.native, item_id: "file" } };
  const anchor = { role: "assistant" as const, type: "text", seq: 1, content: "Anchor", runtime_metadata: identity };
  useSessionStore.setState({ messages: { s: [anchor] } });
  const first = { ...page("", 1, 3), child: { ...page("").child, runtime_metadata: identity }, messages: [
    { role: "assistant", type: "tool_use", tool_name: "Read", seq: 2, runtime_metadata },
    { ...anchor, seq: 3, content: "Later row" },
  ] };
  const output = { role: "tool" as const, type: "tool_result", seq: 11, content: "Selected output", runtime_metadata };
  const fetch = vi.fn().mockResolvedValueOnce(respond(first)).mockResolvedValueOnce(respond({ ...first, has_more: true }))
    .mockResolvedValueOnce(respond({ ...first, messages: [output], next_after_seq: 11 }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} owner={nativeWorkKey(identity, "child", "turn")} requireNativeReference />);
  await screen.findByText("Later row");
  act(() => useSessionStore.getState().addMessage("s", output));
  fireEvent.click(screen.getByRole("button", { name: /Selected output/ }));
  const original = screen.getByText("Selected output");
  act(() => {
    useSessionStore.getState().setConnected(false);
    useSessionStore.getState().setConnected(true);
  });
  const more = await screen.findByRole("button", { name: "More saved items" });
  expect(original.isConnected).toBe(true);
  await act(async () => fireEvent.click(more));
  expect(fetch.mock.calls[2][0]).toContain("after_seq=3");
  expect(screen.getByText("Selected output")).toBe(original);
});

test("reconnect keeps the selected 51st item beyond the refreshed first page without advancing its cursor", async () => {
  const metadata = { request_id: "r", attempt_id: "a", native: {
    thread_id: "child", turn_id: "turn", root_thread_id: "root", root_turn_id: "root-turn",
  } };
  const row = (seq: number) => ({ role: "assistant" as const, type: "text", seq,
    content: `Detail ${seq}`, runtime_metadata: metadata });
  useSessionStore.setState({ messages: { s: [row(1)] }, lastAppliedSeq: { s: 50 } });
  const body = page("Detail 1", 1, 50);
  const first = { ...body, child: { ...body.child, runtime_metadata: metadata },
    messages: Array.from({ length: 50 }, (_, i) => row(i + 1)) };
  const refresh = deferred<Response>();
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(respond(first))
    .mockReturnValueOnce(refresh.promise)
    .mockResolvedValueOnce(respond({ ...first, messages: [row(51), row(52), row(53)], next_after_seq: 53 }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} owner={nativeWorkKey(metadata, "child", "turn")} requireNativeReference />);
  await screen.findByText("Detail 50");
  act(() => { useSessionStore.getState().addMessage("s", row(51)); });
  const selected = screen.getByText("Detail 51").firstChild!;
  document.getSelection()!.setBaseAndExtent(selected, 7, selected, 9);
  act(() => {
    useSessionStore.getState().setConnected(false);
    useSessionStore.getState().setConnected(true);
  });
  act(() => { useSessionStore.getState().addMessage("s", row(52)); });
  const added = screen.getByText("Detail 52").firstChild!;
  await act(async () => refresh.resolve(respond({ ...first, has_more: true })));
  const more = await screen.findByRole("button", { name: "More saved items" });
  expect(screen.getByText("Detail 51").firstChild).toBe(selected);
  expect(screen.getByText("Detail 52").firstChild).toBe(added);
  expect(document.getSelection()?.toString()).toBe("51");
  expect(fetch).toHaveBeenCalledTimes(2);
  fireEvent.click(more);
  await screen.findByText("Detail 53");
  expect(fetch.mock.calls[2][0]).toContain("after_seq=50");
  expect(screen.getByText("Detail 51").firstChild).toBe(selected);
  expect(document.getSelection()?.toString()).toBe("51");
});

test("a shorter reconnect page checks the previously read range before allowing continuation", async () => {
  const runtime_metadata = { request_id: "r", attempt_id: "a", native: {
    thread_id: "child", turn_id: "turn", root_thread_id: "root", root_turn_id: "root-turn" } };
  const owner = nativeWorkKey(runtime_metadata, "child", "turn");
  useSessionStore.setState({ messages: { s: [{ role: "assistant", type: "text", seq: 1, content: "Anchor", runtime_metadata }] } });
  const data = (seq: number, text: string, has_more = true) => {
    const saved = page(text, 1, seq);
    return respond({ ...saved, child: { ...saved.child, runtime_metadata }, has_more });
  };
  const fetch = vi.fn().mockResolvedValueOnce(data(2, "First")).mockResolvedValueOnce(data(4, "Second"))
    .mockResolvedValueOnce(data(2, "First")).mockResolvedValueOnce(data(3, "Missing item"))
    .mockResolvedValueOnce(data(4, "Second")).mockResolvedValueOnce(data(5, "Later", false));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} owner={owner} requireNativeReference />);
  fireEvent.click(await screen.findByText("More saved items"));
  await screen.findByText("Second");
  await act(async () => {
    useSessionStore.getState().setConnected(false);
    useSessionStore.getState().setConnected(true);
  });
  expect(fetch.mock.calls.slice(3).map(([url]) => new URL(url, document.baseURI).searchParams.get("after_seq"))).toEqual(["2", "3"]);
  expect(screen.getByText("Missing item")).toBeVisible();
  fireEvent.click(screen.getByText("More saved items"));
  expect(await screen.findByText("Later")).toBeVisible();
  expect(fetch.mock.calls[5][0]).toContain("after_seq=4");
});

test("reconnect preserves the verified detail selection while retiring the previous read", async () => {
  const identity = { request_id: "request", attempt_id: "attempt", native: {
    thread_id: "child", turn_id: "turn", root_thread_id: "root", root_turn_id: "root-turn",
  } };
  const owner = nativeWorkKey(identity, "child", "turn");
  const row = { role: "assistant" as const, type: "text", seq: 5, content: "Saved", runtime_metadata: identity };
  useSessionStore.setState({ messages: { s: [row] } });
  const body = page("Selected detail", 5, 6);
  const data = { ...body, child: { ...body.child, runtime_metadata: identity }, has_more: true };
  const old = deferred<Response>();
  const current = deferred<Response>();
  const fetch = vi.fn<typeof globalThis.fetch>().mockResolvedValueOnce(respond(data))
    .mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise);
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={5} owner={owner} requireNativeReference />);
  const text = (await screen.findByText("Selected detail")).firstChild!;
  const more = screen.getByRole("button", { name: "More saved items" });
  fireEvent.click(more);
  document.getSelection()!.setBaseAndExtent(text, 0, text, 8);
  act(() => {
    useSessionStore.getState().setConnected(false);
    useSessionStore.getState().setConnected(true);
  });
  expect(fetch.mock.calls[1][1]?.signal?.aborted).toBe(true);
  expect(text.isConnected).toBe(true);
  expect(document.getSelection()?.toString()).toBe("Selected");
  await act(async () => old.resolve(respond({ ...data, messages: page("Retired", 5, 7).messages })));
  expect(screen.queryByText("Retired")).toBeNull();
  expect(screen.getByRole("status")).toHaveTextContent("Loading saved details");
  await act(async () => current.resolve(respond(data)));
  expect(screen.getByText("Selected detail").firstChild).toBe(text);
  expect(document.getSelection()?.toString()).toBe("Selected");
  expect(more.isConnected).toBe(false);
  more.click();
  expect(fetch).toHaveBeenCalledTimes(3);
});

test("an earlier verified reference does not restart a pending first read", async () => {
  const identity = { request_id: "request", attempt_id: "attempt", native: {
    thread_id: "child", turn_id: "turn", root_thread_id: "root", root_turn_id: "root-turn",
  } };
  const owner = nativeWorkKey(identity, "child", "turn");
  const row = { role: "assistant" as const, type: "text", seq: 5, content: "Saved", runtime_metadata: identity };
  useSessionStore.setState({ lastAppliedSeq: {} });
  applyTranscript("s", { messages: [row], oldest_loaded_seq: 5, next_message_seq: 6, has_more_messages: true });
  const pending = deferred<Response>();
  const fetch = vi.fn(() => pending.promise);
  vi.stubGlobal("fetch", fetch);
  const view = render(<NativeSubagentDetails sessionId="s" anchorSeq={5} owner={owner} requireNativeReference />);
  act(() => {
    const store = useSessionStore.getState();
    expect(store.prependMessages("s", [{ ...row, seq: 3 }], 3, false,
      { window: store.messageWindows.s, beforeSeq: 5 }).state).toBe("merged");
    view.rerender(<NativeSubagentDetails sessionId="s" anchorSeq={3} owner={owner} requireNativeReference />);
  });
  expect(fetch).toHaveBeenCalledTimes(1);
  const body = page("Initial detail", 5, 6);
  await act(async () => pending.resolve(respond({ ...body, child: { ...body.child, runtime_metadata: identity } })));
  expect(screen.getByText("Initial detail")).toBeVisible();
});

test.each(["old control", "identity restored before commit", "in-flight page"])(
  "retires a revoked native detail reference before React commits (%s)", async (scenario) => {
    const identity = { request_id: "request", attempt_id: "attempt", native: {
      thread_id: "child", turn_id: "turn", root_thread_id: "root", root_turn_id: "root-turn",
    } };
    const owner = nativeWorkKey(identity, "child", "turn");
    const anchor = { role: "tool" as const, type: "tool_result", seq: 5, content: "Child output", runtime_metadata: identity };
    const earlier = { ...anchor, seq: 3 };
    useSessionStore.setState({ lastAppliedSeq: {} });
    expect(applyTranscript("s", { messages: [anchor], oldest_loaded_seq: 5, next_message_seq: 6, has_more_messages: true })).toBe(true);
    const initialWindow = useSessionStore.getState().messageWindows.s;
    const responses: ((response: Response) => void)[] = [];
    const fetch = vi.fn<typeof globalThis.fetch>(() => new Promise<Response>((resolve) => { responses.push(resolve); }));
    vi.stubGlobal("fetch", fetch);
    const response = (text: string, seq: number, has_more = false) => {
      const saved = page(text, seq, 6);
      return respond({ ...saved, child: { ...saved.child, runtime_metadata: identity }, has_more });
    };
    const view = render(<NativeSubagentDetails sessionId="s" anchorSeq={5} owner={owner} requireNativeReference />);
    await act(async () => { responses[0](response("Verified page", 5, true)); });
    const more = screen.getByRole("button", { name: "More saved items" });
    act(() => {
      expect(useSessionStore.getState().prependMessages("s", [earlier], 3, false,
        { window: initialWindow, beforeSeq: 5 }).state).toBe("merged");
      view.rerender(<NativeSubagentDetails sessionId="s" anchorSeq={3} owner={owner} requireNativeReference />);
    });
    expect(screen.getByText("Verified page")).toBeVisible();
    expect(fetch).toHaveBeenCalledTimes(1);
    const pending = scenario === "in-flight page";
    if (pending) fireEvent.click(more);
    const count = pending ? 2 : 1;
    expect(fetch).toHaveBeenCalledTimes(count);
    const pendingSignal = fetch.mock.calls[1]?.[1]?.signal;
    const revoke = { role: "system" as const, type: "notice", seq: 5, identity_unavailable: true,
      content: "Read the full record" };
    act(() => {
      expect(applyTranscript("s", { messages: [earlier, revoke], oldest_loaded_seq: 3, next_message_seq: 6 })).toBe(true);
      expect(useSessionStore.getState().messageWindows.s).toBe(initialWindow);
      if (scenario === "identity restored before commit") {
        expect(applyTranscript("s", { messages: [earlier, anchor], oldest_loaded_seq: 3, next_message_seq: 6 })).toBe(true);
      }
      if (pending) expect(pendingSignal?.aborted).toBe(true);
      else more.click();
      expect(fetch).toHaveBeenCalledTimes(count);
    });
    expect(fetch).toHaveBeenCalledTimes(count + 1);
    expect(fetch.mock.calls[count][0]).toContain("/native-details/3?view=browser");
    await act(async () => {
      if (pending) responses[1](response("Late revoked page", 5));
      responses[count](response("Successor page", 3));
    });
    expect(screen.getByText("Successor page")).toBeVisible();
    expect(screen.queryByText("Late revoked page")).not.toBeInTheDocument();
  },
);

test("a stopped helper's saved tool keeps capture counts after refresh", async () => {
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "tool", record: {
    version: 1, source: { kind: "acp", session_id: "child", root_session_id: "root" }, work: { card_id: "helper" },
  } };
  const opening = { role: "assistant", type: "tool_use", seq: 2, runtime_metadata, tool_name: "Read" };
  const patch = { role: "tool", type: "tool_patch", seq: 3, runtime_metadata,
    content: { mode: "update", content: [{ type: "content", content: { type: "text", text: "Saved head…Saved tail" } }] },
    tool_input: { output_capture: { content: { state: "head_tail", received_chars: 1000, omitted_chars: 980 } } } };
  const saved = page("", 1, 3);
  const fetch = vi.fn(async () => respond({ ...saved,
    child: { ...saved.child, runtime_metadata: { request_id: "r", attempt_id: "a", record: runtime_metadata.record } },
    messages: [opening, patch],
  }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  fireEvent.click(await screen.findByRole("button", { name: "Read" }));
  expect(await screen.findByText(/Saved head/)).toHaveTextContent("Saved tail");
  expect(screen.getByText(/Saved head/)).toHaveTextContent("980 of 1000 characters omitted");
  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  fireEvent.click(await screen.findByRole("button", { name: "Read" }));
  expect(await screen.findByText(/Saved head/)).toHaveTextContent("980 of 1000 characters omitted");
  expect(fetch).toHaveBeenCalledTimes(2);
});

async function openHelperBeforeLiveEvents() {
  // The first page supplies the work key. Flush its subscription before sending live frames.
  await act(async () => { render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />); });
}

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
  await openHelperBeforeLiveEvents();
  expect(screen.getByText("Saved child prefix")).toBeVisible();
  const notice = /Helper history was truncated/;
  expect(screen.queryByText(notice)).not.toBeInTheDocument();
  const frame = { type: "subagent", session_id: "s", task_id: "child", card_id: "child", status: "running" };
  act(() => handleWsMessage({ ...frame, runtime_metadata: metadata(true, "open", "other-attempt") }));
  expect(screen.queryByText(notice)).not.toBeInTheDocument();
  act(() => handleWsMessage({ ...frame, runtime_metadata: metadata(true) }));
  expect(screen.getByText(notice)).toBeVisible();
  expect(screen.getByText("Saved child prefix")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(1);
  act(() => useSessionStore.setState({ subagents: {} }));
  fireEvent.click(screen.getByRole("button", { name: "Refresh details" }));
  expect(await screen.findByText(notice)).toBeVisible();
  expect(screen.getByText("Saved child prefix")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(2);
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
  await openHelperBeforeLiveEvents();
  expect(screen.getByText("Saved ACP child output")).toBeVisible();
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
  expect(fetch).toHaveBeenCalledTimes(1);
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

test("saved pages pair concurrent calls and keep long command and result bodies folded", async () => {
  const command = "echo " + "x".repeat(500) + "\necho original-end";
  const opening = (seq: number, tool_call_id: string, command: string) => ({
    role: "assistant", type: "tool_use", seq, tool_name: "Bash", tool_input: { command },
    runtime_metadata: { request_id: "request", attempt_id: "attempt", tool_call_id },
  });
  const result = (seq: number, tool_call_id: string, content: string) => ({
    role: "tool", type: "tool_result", seq, content,
    runtime_metadata: { request_id: "request", attempt_id: "attempt", tool_call_id },
  });
  const output = "first output " + "z".repeat(500) + " original-tail";
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(respond({ ...page("", 1, 3), has_more: true,
    messages: [opening(2, "a", command), opening(3, "b", "echo second")] }))
    .mockResolvedValueOnce(respond({ ...page("", 1, 6), messages: [
      result(4, "b", "second output"), result(5, "a", output), result(6, "orphan", "standalone"),
    ] })));
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  fireEvent.click(await screen.findByRole("button", { name: "More saved items" }));
  await screen.findByText("standalone");
  const buttons = screen.getAllByRole("button").slice(1);
  expect(buttons).toHaveLength(5);
  for (const [index, text] of ["Bash", "first output", "echo second", "second output", "standalone"].entries()) {
    expect(buttons[index]).toHaveTextContent(text);
  }
  expect(screen.queryByText(/original-end|original-tail/)).toBeNull();
  fireEvent.click(buttons[0]);
  fireEvent.click(buttons[1]);
  for (const body of [command, output]) {
    expect(screen.getByText((_, element) => element?.tagName === "PRE" && element.textContent === body)).toBeVisible();
  }
});

test("saved helper tool calls show arguments without raw audit data", async () => {
  const parameters = { pattern: "original input", id: "business-id", nullable: null, request_context: { request_id: "business-request" } };
  const input = { ...parameters, native_item: { type: "mcpToolCall", id: "native-audit-id", arguments: parameters } };
  const fetch = vi.fn().mockResolvedValue(respond({ ...page(""), messages: [{ role: "assistant", type: "tool_use",
    tool_name: "mcp__wiki__search", tool_input: input, seq: 2, runtime_metadata: { request_id: "request", attempt_id: "attempt",
      native: { thread_id: "child", turn_id: "turn", root_thread_id: "root", root_turn_id: "turn", item_id: "native-audit-id" } } }] }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  fireEvent.click(await screen.findByRole("button", { name: /mcp__wiki__search/ }));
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
  fireEvent.click(screen.getByRole("button", { name: /Result.*Saved result preview/ }));
  expect(await screen.findByText("Complete result for this child")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: /Inspect file/ }));
  fireEvent.click(screen.getByRole("button", { name: "View full message" }));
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
  await openHelperBeforeLiveEvents();
  expect(screen.getByText(/Helper history was not collected/)).toBeVisible();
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
  await openHelperBeforeLiveEvents();
  expect(screen.getByText("Old")).toBeVisible();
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

test("a late full read cannot undo a paged replacement and live appends", async () => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "child", root_session_id: "root" },
    work: { card_id: "child" },
  } };
  const patch = { message_id: "note", mode: "patch", replace_content: true, recipient_session_id: "child" };
  const saved = (seq: number, content: string) => ({ role: "system", type: "text", seq, content, runtime_metadata,
    tool_input: { acp_session_message: patch } });
  const first = page("");
  const part = (seq: number, content: string, has_more: boolean) => ({ ...first, next_after_seq: seq, has_more,
    child: { ...first.child, runtime_metadata }, messages: [{ ...saved(seq, content),
      body_state: "preview", detail_ref: `/api/sessions/s/messages/${seq}` }] });
  const old = deferred<Response>();
  const fetch = vi.fn().mockResolvedValueOnce(respond(part(2, "Old…", true))).mockReturnValueOnce(old.promise)
    .mockResolvedValueOnce(respond(part(4, "New…", false)))
    .mockResolvedValueOnce(respond({ ...saved(4, "New complete"), tool_input: {
      acp_session_message: { ...patch, blocks: [{ type: "image", data: "saved block" }] },
    } }));
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  fireEvent.click(await screen.findByRole("button", { name: "View full message" }));
  const frame = { type: "assistant_text", session_id: "s", runtime_metadata };
  act(() => {
    useSessionStore.getState().setActiveAttempt("s", { request_id: "request", attempt_id: "attempt" });
    for (const [index, content] of [" first", " second"].entries()) {
      handleWsMessage({ ...frame, seq: 11 + index, content,
        tool_input: { acp_session_message: { message_id: "note", mode: "append" } } });
    }
    handleWsMessage({ ...frame, seq: 13, content: "",
      tool_input: { acp_session_message: { message_id: "note", mode: "patch", recipient_session_id: null } } });
  });
  expect(screen.getByText("Old…")).toBeVisible();
  expect(fetch.mock.calls[1][1].signal.aborted).toBe(false);
  // The replacement DOM can appear before the previous reader's effect cleanup.
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "More saved items" }));
  });
  expect(await screen.findByText("New… first second")).toBeVisible();
  expect(fetch.mock.calls[1][1].signal.aborted).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: "View full message" }));
  await act(async () => old.resolve(respond(saved(2, "Retired"))));
  expect(fetch.mock.calls[3][0]).toBe("/api/sessions/s/messages/4?view=browser");
  expect(await screen.findByText("New complete first second")).toBeVisible();
  expect(screen.getByText(/saved block/)).toHaveTextContent('"recipient_session_id": null');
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
  fireEvent.click(await screen.findByRole("button", { name: "Inspect" }));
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
  await openHelperBeforeLiveEvents();
  expect(screen.getByText("First page")).toBeVisible();
  act(() => handleWsMessage({ ...next, session_id: "s", body_state: undefined, detail_ref: undefined, tool_patch_omitted: undefined,
    content: { ...next.content, raw_input: { kept: false } } }));
  fireEvent.click(screen.getByRole("button", { name: "Updated" }));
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
  const earlierRead = new Promise<Response>((resolve) => { finishEarlier = resolve; });
  const fetch = vi.fn(async (input: string) => {
    const url = new URL(input, "http://test");
    if (url.pathname.endsWith("/52/tool-context")) return earlierRead;
    if (url.pathname.endsWith("/102/tool-context")) {
      return respond({ message: later, predecessors: [opening, result, latestInput, earlier], references: [] });
    }
    if (url.pathname === "/api/sessions/s/native-details/1") {
      const after = url.searchParams.get("after_seq");
      if (after === null) return respond({ ...state, messages: first.messages.map((row) => ({ ...row, runtime_metadata })) });
      if (after === "51") return respond({ ...state, messages: [{ ...earlier, tool_context_deferred: true }], next_after_seq: 101 });
      if (after === "101") return respond({ ...state, messages: [{ ...later, tool_context_deferred: true }], next_after_seq: 104, has_more: false });
    }
    throw new Error("Unexpected saved detail request");
  });
  vi.stubGlobal("fetch", fetch);
  render(<NativeSubagentDetails sessionId="s" anchorSeq={1} />);
  fireEvent.click(await screen.findByRole("button", { name: "More saved items" }));
  await screen.findByText(/Loading earlier saved tool fields/);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "More saved items" })));
  expect(await screen.findByText("Latest saved output")).toBeVisible();
  expect(screen.getByText(/latest-read/)).toBeVisible();
  expect(screen.queryByText(/old-read/)).toBeNull();
  await act(async () => finishEarlier(new Response("", { status: 503 })));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByText(/latest-read/)).toBeVisible();
  expect(screen.getByText("Latest saved output")).toBeVisible();
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("after_seq=101"), expect.anything());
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
  expect(screen.getByRole("button", { name: /Bash\s*true/ })).toBeInTheDocument();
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
