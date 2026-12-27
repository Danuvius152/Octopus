/** Readable delegation cards associate only with their canonical call and round receipt. */
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { Profiler } from "react";
import { deferred } from "../test-support/deferred";

import { AgentDelegationRequestCard } from "./AgentDelegationRequestCard";
import { DelegationRounds } from "./DelegationRounds";
import { MessageBubble } from "./MessageBubble";
import { handleWsMessage } from "../hooks/useWebSocket";
import { refreshDelegations } from "../lib/delegationReads";
import { observeSession } from "../lib/hydrateSession";
import { useSessionStore, type Delegation, type Message, type SessionInfo } from "../stores/sessionStore";

const metadata = (call = "call-current", work = "round-current", receipt = true) => ({
  request_id: `request-${call}`, attempt_id: `attempt-${call}`, tool_call_id: call,
  receipt: receipt ? { kind: "delegation" as const, delegation_id: "child", work_id: work } : null,
});
const toolUse = (call = "call-current"): Message => ({
  role: "assistant", type: "tool_use", tool_use_id: "item_0", tool_name: "mcp__ask_agent__ask",
  tool_input: { name: "Vera", request: "review the readme" }, runtime_metadata: metadata(call, "", false),
});
const result = (call = "call-current", work = "round-current"): Message => ({
  role: "tool", type: "tool_result", tool_use_id: "item_0", runtime_metadata: metadata(call, work),
  content: "Readable delegation accepted receipt",
});
const delegation = (overrides: Partial<Delegation> = {}): Delegation => ({
  delegation_id: "child", sub_session_id: "child", parent_session_id: "parent", work_id: "round-current",
  target_agent_id: "vera-agent", target_agent_name: "Vera", request: "review the readme", state: "running",
  created_at: "2026-10-14T00:00:00Z", finished_at: null, error: null, ...overrides,
});
const card = (message = toolUse(), agentName = "Vera", files?: string[]) => <AgentDelegationRequestCard
  sessionId="parent" message={message} agentName={agentName} request="review the readme" files={files} />;

function stubPendingReads() {
  const replies: ((response: Response) => void)[] = [];
  vi.stubGlobal("fetch", vi.fn(() => {
    const read = deferred<Response>();
    replies.push(read.resolve);
    return read.promise;
  }));
  return replies;
}

beforeEach(() => {
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "token" }, true);
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify([delegation()]))));
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); });

it("opens the server window without a transcript and keeps exact history outside it", async () => {
  const earlier = delegation({ work_id: "earlier", state: "completed" });
  const later = delegation({ work_id: "later", state: "completed" });
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json([later, earlier]))
    .mockResolvedValueOnce(Response.json({ ...earlier, work_id: "history" })));
  render(<DelegationRounds sessionId="parent" />);
  expect(fetch).not.toHaveBeenCalled();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Delegation rounds" })));
  await act(async () => { await refreshDelegations("parent", { ...earlier, work_id: "history" }).done; });
  expect(useSessionStore.getState().delegations.parent).toHaveLength(3);
  expect(screen.getByRole("dialog")).toHaveTextContent(/Work later.*Work earlier/);
  expect(screen.getByRole("dialog")).not.toHaveTextContent("history");
});

it("rechecks starts, continuations and outside deliveries once per batch, in collection order", async () => {
  vi.useFakeTimers();
  const first = delegation({ work_id: "one" });
  const next = delegation({ work_id: "two" });
  const done = delegation({ work_id: "outside", state: "completed" });
  const start = (work_id: string) => handleWsMessage({ type: "delegation_started", session_id: "parent",
    delegation_id: "child", work_id });
  const deliver = (row: Delegation) => handleWsMessage({ type: "delegation_delivery", session_id: "parent", delegation: row });
  const replies = stubPendingReads();
  render(<DelegationRounds sessionId="parent" />);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Delegation rounds" })));
  await act(async () => replies[0](Response.json([])));
  expect(screen.getByText("No delegation rounds.")).toBeVisible();
  await act(async () => { start("one"); start("one"); });
  expect(replies).toHaveLength(2);
  expect(screen.getByRole("button", { name: "Loading rounds…" })).toBeDisabled();
  await act(async () => replies[1](Response.json([first])));
  expect(screen.getByText(/Work one/)).toBeVisible();
  expect(replies).toHaveLength(2);
  const finished = { ...first, state: "completed" as const };
  await act(async () => { deliver(finished); start("two"); });
  expect(replies).toHaveLength(3);
  await act(async () => replies[2](Response.json([next, finished])));
  expect(screen.getByRole("dialog")).toHaveTextContent(/Work two.*Work one/);
  await act(async () => { deliver(done); deliver(done); start("outside"); });
  expect(replies).toHaveLength(4);
  expect(screen.getByRole("button", { name: "Loading rounds…" })).toBeDisabled();
  await act(async () => replies[3](Response.json([next, done, finished])));
  expect(screen.getByRole("dialog")).toHaveTextContent(/Work two.*Work outside.*Work one/);
  await act(async () => { deliver(done); start("one"); start("two"); });
  expect(replies).toHaveLength(4);
});

it("confirms a start after an older list misses it and independently confirms an outside terminal", async () => {
  vi.useFakeTimers();
  const first = delegation({ work_id: "first" });
  const terminal = delegation({ work_id: "outside", state: "completed" });
  const replies = stubPendingReads();
  render(<DelegationRounds sessionId="parent" />);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Delegation rounds" })));
  const start = { type: "delegation_started", session_id: "parent", delegation_id: "child", work_id: "first" };
  await act(async () => { handleWsMessage(start); handleWsMessage(start); });
  expect(replies).toHaveLength(1);
  await act(async () => replies[0](Response.json([])));
  expect(replies).toHaveLength(2);
  expect(screen.getByRole("button", { name: "Loading rounds…" })).toBeDisabled();
  await act(async () => replies[1](Response.json([first])));
  expect(screen.getByText(/Work first/)).toBeVisible();
  const done = { type: "delegation_delivery", session_id: "parent", delegation: terminal };
  await act(async () => { handleWsMessage(done); handleWsMessage(done); });
  expect(replies).toHaveLength(3);
  expect(screen.queryByText(/Work outside/)).toBeNull();
  await act(async () => replies[2](Response.json([terminal, first])));
  expect(screen.getByRole("dialog")).toHaveTextContent(/Work outside.*Work first/);
  await act(async () => { handleWsMessage(done); handleWsMessage({ ...start, work_id: "outside" }); });
  expect(replies).toHaveLength(3);
  await act(async () => useSessionStore.getState().setConnected(true));
  expect(replies).toHaveLength(4);
  await act(async () => replies[3](Response.json([delegation({ work_id: "missed" }), terminal, first])));
  expect(screen.getByRole("dialog")).toHaveTextContent(/Work missed.*Work outside.*Work first/);
});

it("reads over HTTP while offline and stops reading when the account is gone", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([])));
  render(<DelegationRounds sessionId="parent" />);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Delegation rounds" })));
  expect(fetch).toHaveBeenCalledTimes(1);
  await act(async () => useSessionStore.getState().setConnected(true));
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => {
    handleWsMessage({ type: "delegation_started", session_id: "parent", delegation_id: "child", work_id: "stale" });
    useSessionStore.getState().setToken("");
  });
  await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
  expect(fetch).toHaveBeenCalledTimes(2);
});

it.each(["before", "after"])("confirms the window once when WS ends the last round %s the first list arrives", async (timing) => {
  vi.useFakeTimers();
  const recent = Array.from({ length: 25 }, (_, i) => delegation({ work_id: String(i), state: "completed" }));
  const initial = [...recent, delegation()];
  let release!: (response: Response) => void;
  let rows = initial;
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(rows))
    .mockImplementationOnce(() => new Promise<Response>((resolve) => { release = resolve; })));
  render(<DelegationRounds sessionId="parent" />);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Delegation rounds" })));
  expect(fetch).toHaveBeenCalledTimes(1);
  if (timing === "after") {
    await act(async () => release(Response.json(initial)));
    expect(screen.getByTitle("Cancel delegation")).toBeTruthy();
  }
  const before = vi.mocked(fetch).mock.calls.length;
  rows = recent;
  const event = { type: "delegation_delivery", session_id: "parent",
    delegation: delegation({ state: "completed", terminal_disposition: "accepted" }) };
  await act(async () => handleWsMessage(event));
  if (timing === "before") await act(async () => release(Response.json(initial)));
  expect(screen.getAllByText("completed")).toHaveLength(25);
  expect(screen.queryByText(/Work round-current/)).toBeNull();
  await act(async () => { handleWsMessage(event); await vi.advanceTimersByTimeAsync(10000); });
  expect(fetch).toHaveBeenCalledTimes(before + 1);
});

it.each(["hydration first", "window first", "within limit"])("reopens during independent hydration after a delivery (%s)", async (order) => {
  vi.useFakeTimers();
  const overfull = order !== "within limit";
  useSessionStore.setState({ dispatchGeneration: "service" });
  const recent = Array.from({ length: overfull ? 25 : 24 }, (_, i) => delegation({ work_id: String(i), state: "completed" }));
  const initial = [...recent, delegation()];
  useSessionStore.getState().setDelegations("parent", initial);
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(initial)));
  render(<DelegationRounds sessionId="parent" />);
  const open = () => fireEvent.click(screen.getByRole("button", { name: "Delegation rounds" }));
  await act(async () => { open(); });
  expect(screen.getByTitle("Cancel delegation")).toBeTruthy();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Close" })));
  expect(screen.queryByRole("dialog")).toBeNull();

  const reads: { reply: (response: Response) => void; signal: AbortSignal }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init: RequestInit) => {
    if (url.endsWith("/delegations")) return new Promise<Response>((reply) => reads.push({ reply, signal: init.signal! }));
    if (url.includes("?view=browser")) return Response.json({ id: "parent", messages: [], active_attempt: null,
      dispatch_state: { generation: "service", revision: 1, paused: false, active_request_id: null, active_operation: null, items: [] } });
    return Response.json([]);
  }));
  const hydration = observeSession("parent");
  try {
    await act(async () => { await expect(hydration.done).resolves.toMatchObject({ id: "parent" }); });
    const event = { type: "delegation_delivery", session_id: "parent", delegation: delegation({ state: "completed" }) };
    await act(async () => handleWsMessage(event));
    expect(reads).toHaveLength(1);
    await act(async () => { open(); });
    expect(reads).toHaveLength(overfull ? 2 : 1);
    if (order === "window first") await act(async () => reads[1].reply(Response.json(recent)));
    expect(reads[0].signal.aborted).toBe(false);
    await act(async () => reads[0].reply(Response.json(initial)));
    if (order === "hydration first") await act(async () => reads[1].reply(Response.json(recent)));
    expect(screen.getAllByText("completed")).toHaveLength(25);
    expect(screen.queryByTitle("Cancel delegation")).toBeNull();
    await act(async () => { handleWsMessage(event); await vi.advanceTimersByTimeAsync(10000); });
    expect(reads).toHaveLength(overfull ? 2 : 1);
  } finally { hydration.cancel(); }
});

it.each([1, 2])("rechecks a newly finished continuation when the confirmation drops %i older rounds", async (dropped) => {
  vi.useFakeTimers();
  const recent = Array.from({ length: 25 }, (_, i) => delegation({ work_id: `recent-${i}`, state: "completed" }));
  const old = [delegation({ work_id: "first" }), delegation({
    delegation_id: "another", sub_session_id: "another", work_id: "second",
  })].slice(0, dropped);
  const next = delegation({ work_id: "continuation" });
  const finish = (row: Delegation) => handleWsMessage({ type: "delegation_delivery", session_id: "parent",
    delegation: { ...row, state: "completed", terminal_disposition: "accepted" } });
  const replies = stubPendingReads();
  render(<DelegationRounds sessionId="parent" />);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Delegation rounds" })));
  await act(async () => old.forEach(finish));
  await act(async () => replies[0](Response.json([...recent, ...old])));
  expect(replies).toHaveLength(2);
  // The next work finishes after the server sampled it, before it becomes a window member.
  await act(async () => finish(next));
  expect(replies).toHaveLength(2);
  await act(async () => replies[1](Response.json([next, ...recent])));
  expect(replies).toHaveLength(3);
  expect(screen.queryByTitle("Cancel delegation")).toBeNull();
  await act(async () => replies[2](Response.json([{ ...next, state: "completed" }, ...recent.slice(0, 24)])));
  expect(screen.getAllByText("completed")).toHaveLength(25);
  expect(screen.getByText(/Work continuation/)).toBeTruthy();
  expect(screen.queryByText(/Work recent-24/)).toBeNull();
  await act(async () => { finish(next); await vi.advanceTimersByTimeAsync(10000); });
  expect(replies).toHaveLength(3);
});

it.each(["failed", "stale"])("allows manual retry after a %s confirmation without polling", async (outcome) => {
  vi.useFakeTimers();
  const recent = Array.from({ length: 25 }, (_, i) => delegation({ work_id: String(i), state: "completed" }));
  const initial = [...recent, delegation()];
  let release!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn().mockImplementationOnce(() => new Promise<Response>((resolve) => { release = resolve; }))
    .mockResolvedValueOnce(outcome === "failed" ? new Response(null, { status: 503 }) : Response.json(initial))
    .mockResolvedValueOnce(Response.json(recent)));
  render(<DelegationRounds sessionId="parent" />);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Delegation rounds" })));
  const event = { type: "delegation_delivery", session_id: "parent", delegation: delegation({ state: "completed" }) };
  await act(async () => handleWsMessage(event));
  await act(async () => release(Response.json(initial)));
  if (outcome === "failed") expect(screen.getByRole("alert")).toHaveTextContent("Could not confirm the current list");
  expect(screen.getByText(/Work round-current/)).toBeTruthy();
  expect(screen.queryByTitle("Cancel delegation")).toBeNull();
  await act(async () => { handleWsMessage(event); await vi.advanceTimersByTimeAsync(10000); });
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Refresh rounds" })));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getAllByText("completed")).toHaveLength(25);
  expect(fetch).toHaveBeenCalledTimes(3);
});

it.each([false, true])("shares transport across two cards without borrowing failed hydration (held detail=%s)", async (held) => {
  vi.useFakeTimers();
  const replies: ((response: Response) => void)[] = [];
  const rows = [delegation(), delegation({ work_id: "other-work", target_agent_name: "Weber" })];
  let finishDetail!: (response: Response) => void;
  const detailResponse = new Promise<Response>((resolve) => { finishDetail = resolve; });
  vi.stubGlobal("fetch", vi.fn((url: string) => {
    if (url.endsWith("/delegations")) return new Promise<Response>((resolve) => replies.push(resolve));
    if (url.includes("?view=browser")) return detailResponse;
    return Promise.resolve(Response.json([]));
  }));
  useSessionStore.getState().setMessages("parent", [toolUse(), result(), toolUse("other-call"), result("other-call", "other-work")]);
  useSessionStore.getState().setDelegations("parent", rows);
  render(<>{card()}{card(toolUse("other-call"), "Weber")}</>);
  const hydration = observeSession("parent");
  const failed = expect(hydration.done).rejects.toThrow("HTTP 503");
  try {
    if (!held) { finishDetail(Response.json({}, { status: 503 })); await failed; }
    expect(replies).toHaveLength(1);
    await act(async () => replies[0](Response.json(rows)));
    expect(screen.getAllByText("running")).toHaveLength(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
    expect(replies).toHaveLength(2);
    if (held) { finishDetail(Response.json({}, { status: 503 })); await failed; }
    await act(async () => replies[1](Response.json(rows.map((row) => ({ ...row, state: "completed" })))));
    expect(screen.getAllByText("completed")).toHaveLength(2);
  } finally { hydration.cancel(); }
});

it("issues confirmation after an unknown cancel while the older ordinary GET is still in flight", async () => {
  const replies: ((response: Response) => void)[] = [];
  const events: string[] = [];
  vi.stubGlobal("fetch", vi.fn((_url: string, init?: RequestInit) => {
    events.push(init?.method || "GET");
    if (init?.method === "POST") return Promise.reject(new Error("ACK lost"));
    return new Promise<Response>((resolve) => replies.push(resolve));
  }));
  useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
  useSessionStore.getState().setDelegations("parent", [delegation()]);
  render(card());
  await act(async () => fireEvent.click(screen.getByTitle("Cancel delegation")));
  expect(screen.getByRole("alert")).toHaveTextContent("unconfirmed");
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Refresh status" })));
  expect(events).toEqual(["GET", "POST", "GET"]);
  await act(async () => replies[1](Response.json(delegation({ state: "cancelled" }))));
  await act(async () => replies[0](Response.json([delegation()])));
  expect(screen.getByText("cancelled")).toBeTruthy();
  expect(events.filter((method) => method === "POST")).toHaveLength(1);
});

it.each([false, true])("does not confirm a later receipt's absence with an older GET (live row=%s)", async (liveRow) => {
  vi.useFakeTimers();
  const replies = stubPendingReads();
  useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
  const view = render(card());
  await act(async () => {
    useSessionStore.getState().setMessages("parent", [toolUse(), result(), toolUse("new-call"), result("new-call", "new-work")]);
    if (liveRow) handleWsMessage({ type: "delegation_delivery", session_id: "parent", delegation: delegation({ work_id: "new-work" }) });
  });
  view.rerender(<>{card()}{card(toolUse("new-call"))}</>);
  expect(replies).toHaveLength(1);
  await act(async () => replies[0](Response.json([])));
  // The older collection can only trigger an exact lookup for the original reader.
  expect(replies).toHaveLength(2);
  await act(async () => replies[1](new Response(null, { status: 404 })));
  await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
  expect(replies).toHaveLength(3);
  await act(async () => replies[2](Response.json([delegation({ work_id: "new-work", state: "completed" })])));
  expect(screen.getByText("completed")).toBeTruthy();
  expect(screen.getByText("status unavailable")).toBeTruthy();
});

it("ends only the missing exact-work demand while the other work continues refreshing", async () => {
  vi.useFakeTimers();
  const replies = stubPendingReads();
  useSessionStore.getState().setMessages("parent", [toolUse(), result(), toolUse("other-call"), result("other-call", "other-work")]);
  const other = delegation({ work_id: "other-work", target_agent_name: "Weber" });
  const view = render(<>{card()}{card(toolUse("other-call"), "Weber")}</>);
  await act(async () => replies[0](Response.json([other])));
  await act(async () => replies[1](new Response(null, { status: 404 })));
  expect(screen.getByText("status unavailable")).toBeTruthy();
  expect(screen.getByText("running")).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
  expect(replies).toHaveLength(3);
  await act(async () => replies[2](Response.json([other, delegation({ work_id: "new-round" })])));
  expect(screen.getByText("status unavailable")).toBeTruthy();
  view.rerender(card());
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  expect(replies).toHaveLength(3);
});

it("keeps one failure budget across cards, pauses after three failures and offers a fresh explicit read", async () => {
  vi.useFakeTimers();
  let calls = 0;
  vi.stubGlobal("fetch", vi.fn(async () => {
    calls++;
    if (calls < 3) return Response.json({ detail: "Offline" }, { status: 503 });
    if (calls === 3) return Response.json({ invalid: "collection" });
    return Response.json(delegation({ state: "completed" }));
  }));
  useSessionStore.getState().setMessages("parent", [toolUse(), result(), toolUse("other-call"), result("other-call", "other-work")]);
  useSessionStore.getState().setDelegations("parent", [delegation(), delegation({ work_id: "other-work" })]);
  const view = render(card());
  await act(async () => {});
  expect(calls).toBe(1);
  view.rerender(<>{card()}{card(toolUse("other-call"), "Weber")}</>);
  expect(calls).toBe(1);
  await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
  expect(calls).toBe(3);
  expect(screen.getAllByRole("alert")).toHaveLength(2);
  view.rerender(<>{card()}{card(toolUse("other-call"), "Weber")}{card()}</>);
  expect(calls).toBe(3);
  expect(screen.getAllByRole("alert")).toHaveLength(3);
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  expect(calls).toBe(3);
  await act(async () => fireEvent.click(screen.getAllByRole("button", { name: "Refresh status" })[0]));
  expect(calls).toBe(4);
  expect(screen.getAllByText("completed")).toHaveLength(2);
  expect(screen.getByRole("alert")).toHaveTextContent("could not be confirmed");
});

it("keeps a newer live phase and reports a failed exact confirmation independently", async () => {
  const read = deferred<Response>();
  const current = delegation({ phase: "waiting_answer" });
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json([delegation()]))
    .mockResolvedValueOnce(Response.json({ ...delegation(), state: "cancelled" }))
    .mockReturnValueOnce(read.promise).mockResolvedValueOnce(Response.json(current)));
  useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
  useSessionStore.getState().setDelegations("parent", [delegation()]);
  render(card());
  await act(async () => fireEvent.click(screen.getByTitle("Cancel delegation")));
  const refresh = () => screen.getByRole("button", { name: "Refresh status" });
  fireEvent.click(refresh());
  act(() => handleWsMessage({ type: "delegation_delivery", session_id: "parent", delegation: current }));
  await act(async () => read.resolve(Response.json({ detail: "Round unavailable" }, { status: 404 })));
  expect(screen.getByText("Waiting for an answer")).toBeVisible();
  expect(screen.getByRole("alert")).toHaveTextContent("HTTP 404). Round unavailable");
  await act(async () => fireEvent.click(refresh()));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByText("Cancellation requested.")).toBeVisible();
  expect(refresh()).toBeEnabled();
});

it("resumes the usual observation cadence after an exhausted round is confirmed running and reports exhaustion again", async () => {
  vi.useFakeTimers();
  let lists = 0, exact = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") return Response.json({ ...delegation(), state: "cancelled" });
    if (url.endsWith("/delegations")) {
      lists++;
      return Response.json({ detail: "Read paused" }, { status: 503 });
    }
    exact++;
    return Response.json(delegation());
  }));
  useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
  useSessionStore.getState().setDelegations("parent", [delegation()]);
  render(card());
  await act(async () => {});
  await act(async () => fireEvent.click(screen.getByTitle("Cancel delegation")));
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  expect(lists).toBe(3);
  expect(screen.getByRole("alert")).toHaveTextContent("HTTP 503). Read paused");
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Refresh status" })));
  expect(exact).toBe(1);
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByText("Current status refreshed.")).toBeNull();
  expect(screen.queryByText("Refresh status")).toBeNull();
  await act(async () => { await vi.advanceTimersByTimeAsync(1999); });
  expect(lists).toBe(3);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(lists).toBe(4);
  await act(async () => { await vi.advanceTimersByTimeAsync(8000); });
  expect(lists).toBe(6);
  expect(screen.getByRole("alert")).toHaveTextContent("could not be confirmed");
  expect(screen.getByRole("alert")).toHaveTextContent("HTTP 503). Read paused");
  expect(screen.getByText("Cancellation requested.")).toBeVisible();
  expect(screen.getAllByRole("button", { name: "Refresh status" })).toHaveLength(1);
  render(card());
  expect(screen.getAllByText(/HTTP 503.*Read paused/)).toHaveLength(2);
  expect(lists).toBe(6);
  expect(exact).toBe(1);
});

it.each(["completed", "cancelled"] as const)("clears an exhausted observation warning when WS confirms %s", async (state) => {
  vi.useFakeTimers();
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({}, { status: 503 })));
  useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
  useSessionStore.getState().setDelegations("parent", [delegation()]);
  render(card());
  await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
  expect(screen.getByRole("alert")).toHaveTextContent("could not be confirmed");
  await act(async () => handleWsMessage({ type: "delegation_delivery", session_id: "parent", delegation: delegation({ state }) }));
  expect(screen.getByText(state)).toBeTruthy();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByRole("button", { name: "Refresh status" })).toBeTruthy();
});

it("shows a failed exact-round cancel while retaining the original running work", async () => {
  useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
  useSessionStore.getState().setDelegations("parent", [delegation()]);
  vi.stubGlobal("fetch", vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) =>
    init?.method === "POST" ? Response.json({ detail: "Round control unavailable" }, { status: 503 }) : Response.json([delegation()])));
  render(card());
  fireEvent.click(screen.getByTitle("Cancel delegation"));
  expect(await screen.findByRole("alert")).toHaveTextContent("Round control unavailable");
  expect(useSessionStore.getState().delegations.parent[0]).toMatchObject({ state: "running", work_id: "round-current" });
});

it("can cancel the original active round after 25 newer completions", async () => {
  const recent = Array.from({ length: 25 }, (_, i) => delegation({ work_id: String(i), state: "completed" }));
  const rows = [...recent, delegation({ phase: "waiting_answer" })];
  vi.stubGlobal("fetch", vi.fn(async (_url, init?: RequestInit) =>
    init?.method === "POST" ? Response.json({}) : Response.json(rows)));
  useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
  render(card());
  expect(await screen.findByText("Waiting for an answer")).toBeTruthy();
  expect(useSessionStore.getState().delegations.parent).toHaveLength(26);
  await act(async () => fireEvent.click(screen.getByTitle("Cancel delegation")));
  expect(fetch).toHaveBeenLastCalledWith(expect.stringContaining("/child/cancel"), expect.objectContaining({
    method: "POST", body: JSON.stringify({ reason: "cancelled from UI", work_id: "round-current" }),
  }));
});

it("shows a running exact round and sends its captured work on cancellation", async () => {
  useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
  useSessionStore.getState().setDelegations("parent", [delegation()]);
  render(card());
  expect(screen.getByTitle("Vera")).toHaveTextContent("Asked Vera");
  expect(screen.getByText("running")).toBeTruthy();
  await act(async () => fireEvent.click(screen.getByTitle("Cancel delegation")));
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/api/sessions/parent/delegations/child/cancel"),
    expect.objectContaining({ method: "POST", body: JSON.stringify({ reason: "cancelled from UI", work_id: "round-current" }) }));
});

it.each([["completed", "completed"], ["failed", "failed"], ["cancelled", "cancelled"]] as const)(
  "shows the exact %s terminal without a cancel control", (state, label) => {
    useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
    useSessionStore.getState().setDelegations("parent", [delegation({ state })]);
    render(card());
    expect(screen.getByText(label)).toBeTruthy();
    expect(screen.queryByTitle("Cancel delegation")).toBeNull();
  },
);

it.each([
  ["unknown", "Return admission unconfirmed"],
  ["stopped", "Automatic return stopped"],
] as const)("shows completed business independently of %s parent return", (disposition, label) => {
  useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
  useSessionStore.getState().setDelegations("parent", [delegation()]);
  handleWsMessage({ type: "delegation_delivery", session_id: "parent", delegation: delegation({
    state: "completed", terminal_disposition: disposition, terminal_delivery_error: "Original return reason",
  }) });
  render(card());
  expect(screen.getByText("completed")).toBeTruthy();
  expect(screen.getByText(label)).toBeTruthy();
  expect(screen.getByText("Original return reason")).toBeTruthy();
  expect(screen.queryByTitle("Cancel delegation")).toBeNull();
});

it.each([
  ["unknown", "Return admission unconfirmed"],
  ["stopped", "Automatic return stopped"],
  ["closed", "Automatic return stopped"],
  ["unbound", "Automatic return stopped"],
  ["unavailable", "Automatic return stopped"],
  ["not_replayed", "Automatic return not replayed"],
] as const)("shows retained %s disposition without requiring an error string", (disposition, label) => {
  useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
  useSessionStore.getState().setDelegations("parent", [delegation({
    state: "completed", terminal_disposition: disposition, terminal_delivery_error: null,
  })]);
  render(card());
  expect(screen.getByText("completed")).toBeTruthy();
  expect(screen.getByText(label)).toBeTruthy();
});

it("uses the receipt even when readable names, request text and result text differ", () => {
  const accepted = result();
  accepted.content = "Started delegation `wrong-child` to another agent. work_id=wrong-round";
  useSessionStore.getState().setMessages("parent", [toolUse(), accepted]);
  useSessionStore.getState().setDelegations("parent", [
    delegation({ delegation_id: "wrong-child", work_id: "wrong-round" }),
    delegation({ target_agent_name: "Vera", request: "normalized request", state: "completed" }),
  ]);
  render(card(toolUse(), "model-spelled-name"));
  expect(screen.getByTitle("Vera")).toHaveTextContent("Asked Vera");
  expect(screen.getByText("completed")).toBeTruthy();
  expect(screen.queryByTitle("Cancel delegation")).toBeNull();
});

it("keeps repeated provider IDs and an earlier round away from a running continuation", async () => {
  useSessionStore.getState().setMessages("parent", [toolUse("call-old"), result("call-old", "round-old"), toolUse(), result()]);
  useSessionStore.getState().setDelegations("parent", [delegation(), delegation({ work_id: "round-old", state: "completed" })]);
  const { container } = render(<>{card(toolUse("call-old"))}{card()}</>);
  const cards = container.querySelectorAll(".agent-delegation-request");
  expect(cards[0]).toHaveAttribute("data-delegation-state", "completed");
  expect(cards[1]).toHaveAttribute("data-delegation-state", "running");
  expect(screen.getAllByTitle("Cancel delegation")).toHaveLength(1);
  await act(async () => {});
});

it("keeps the selected receipt through an exact round 404 and recovery", async () => {
  const rows = [{ ...toolUse(), seq: 1 }, { ...result(), seq: 2, is_error: false }];
  const store = useSessionStore.getState();
  store.setMessages("parent", rows);
  store.setDelegations("parent", [delegation()]);
  render(<MessageBubble sessionId="parent" message={{ ...rows[0], tool_output_message: rows[1] }} />);
  const details = screen.getByRole("button", { name: "Tool details" });
  details.focus();
  fireEvent.click(details);
  const body = screen.getByText(rows[1].content!);
  const selection = document.getSelection()!;
  selection.setBaseAndExtent(body.firstChild!, 0, body.firstChild!, 8);
  for (const missing of [true, false]) {
    vi.mocked(fetch).mockResolvedValueOnce(missing ? Response.json({}, { status: 404 }) : Response.json(delegation()));
    await act(async () => {
      const read = refreshDelegations("parent", delegation()).done;
      if (missing) await expect(read).rejects.toThrow("HTTP 404");
      else await read;
    });
    expect(screen.queryByTitle("Cancel delegation") !== null).toBe(!missing);
    expect(body).toBeVisible();
    expect(selection.toString()).toBe("Readable");
    expect(details).toHaveFocus();
    expect(details).toHaveAttribute("aria-expanded", "true");
  }
});

it("shows the original failure reason even with the startup receipt collapsed", () => {
  const rows = [{ ...toolUse(), seq: 1 }, { ...result(), seq: 2, is_error: false,
    content: "Started delegation `child`. work_id=round-current. Work state: `failed`. Agent: Vera. Reason: Worker exited" }];
  useSessionStore.getState().setMessages("parent", rows);
  useSessionStore.getState().setDelegations("parent", [delegation({ state: "failed", error: "Worker exited" })]);
  render(<MessageBubble sessionId="parent" message={{ ...rows[0], tool_output_message: rows[1] }} />);
  expect(screen.getByRole("button", { name: "Tool details" })).toHaveAttribute("aria-expanded", "false");
  expect(screen.getByText("Worker exited")).toBeVisible();
});

it("keeps an interrupted round readable without letting it cancel the new continuation", async () => {
  const previous = toolUse("call-before-restart");
  const continued = { ...toolUse(), tool_input: { delegation_id: "child", request: "review again" } };
  const records = [
    delegation({ work_id: "round-before-restart", state: "interrupted", finished_at: "2026-10-14T00:01:00Z", error: "Service shutdown interrupted the delegation" }),
    delegation({ request: "review again" }),
  ];
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(records))));
  useSessionStore.getState().setMessages("parent", [previous, result("call-before-restart", "round-before-restart"), continued, result()]);
  useSessionStore.getState().setDelegations("parent", records);
  await act(async () => {
    render(<><MessageBubble sessionId="parent" message={previous} /><MessageBubble sessionId="parent" message={continued} /></>);
  });

  expect(screen.getByText("interrupted")).toBeTruthy();
  expect(screen.getByText("“review the readme”")).toBeTruthy();
  expect(screen.getByText("Continued").parentElement).toHaveTextContent("Continued Vera");
  expect(screen.getByText("“review again”")).toBeTruthy();
  expect(screen.getAllByTitle("Cancel delegation")).toHaveLength(1);
  await act(async () => fireEvent.click(screen.getByTitle("Cancel delegation")));
  expect(fetch).toHaveBeenCalledWith(expect.stringContaining("/api/sessions/parent/delegations/child/cancel"),
    expect.objectContaining({ method: "POST", body: JSON.stringify({ reason: "cancelled from UI", work_id: "round-current" }) }));
  expect(screen.getByText("interrupted")).toBeTruthy();
});

it("renders the continuation without requiring a name argument", () => {
  const continued = { ...toolUse(), tool_input: { delegation_id: "child", request: "review again" } };
  useSessionStore.getState().setMessages("parent", [continued, result()]);
  useSessionStore.getState().setDelegations("parent", [delegation({ state: "completed" })]);
  render(<MessageBubble sessionId="parent" message={continued} />);
  expect(screen.getByTitle("Vera")).toHaveTextContent("Continued Vera");
  expect(screen.getByText("“review again”")).toBeTruthy();
  expect(screen.getByText("completed")).toBeTruthy();
});

it("waits for a receipt without borrowing a name/request match or claiming running", () => {
  useSessionStore.getState().setDelegations("parent", [delegation()]);
  render(card());
  expect(screen.getByText("awaiting receipt")).toBeTruthy();
  expect(screen.queryByText("running")).toBeNull();
  expect(screen.queryByTitle("Cancel delegation")).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});

it.each([{ delegation_id: null }, { work_id: "" }])("rejects incomplete delegation identities %o", (missing) => {
  const identity = metadata();
  const receipt = { ...identity.receipt!, ...missing };
  useSessionStore.getState().setMessages("parent", [toolUse(), { ...result(), runtime_metadata: { ...identity, receipt } }]);
  useSessionStore.getState().setDelegations("parent", [delegation()]);
  render(card());
  expect(screen.getByText("receipt unavailable")).toBeTruthy();
  expect(screen.queryByTitle("Cancel delegation")).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});

it("keeps a failed call readable without trusting its receipt", () => {
  useSessionStore.getState().setMessages("parent", [toolUse(), { ...result(), is_error: true, content: "Delegation refused" }]);
  useSessionStore.getState().setDelegations("parent", [delegation()]);
  render(card());
  expect(screen.getByText("failed to start")).toBeTruthy();
  expect(screen.queryByTitle("Cancel delegation")).toBeNull();
});

it("silently updates terminal delivery details and removes only the read error", async () => {
  const terminal = delegation({ state: "completed", terminal_disposition: "unknown", terminal_delivery_error: "Missing receipt" });
  useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
  useSessionStore.getState().setDelegations("parent", [terminal]);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json({ detail: "Offline" }, { status: 503 }))
    .mockResolvedValueOnce(Response.json({ ...terminal, terminal_disposition: "stopped", terminal_delivery_error: "Parent closed" })));
  const view = render(card());
  const refresh = () => screen.getByRole("button", { name: "Refresh status" });
  await act(async () => fireEvent.click(refresh()));
  expect(screen.getByRole("alert")).toHaveTextContent("HTTP 503). Offline");
  expect(screen.getByText("Missing receipt")).toBeVisible();
  await act(async () => fireEvent.click(refresh()));
  view.rerender(card());
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByText("Missing receipt")).toBeNull();
  expect(screen.getByText("Parent closed")).toBeVisible();
  expect(screen.queryByText(/Refresh status|Current status refreshed/)).toBeNull();
  expect(refresh()).toBeEnabled();
});

it("reports unavailable exact-round state and stops polling a missing round", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/delegations")
    ? Response.json([delegation()]) : new Response(null, { status: 404 })));
  useSessionStore.getState().setMessages("parent", [toolUse("call-old"), result("call-old", "round-no-longer-retained")]);
  useSessionStore.getState().setDelegations("parent", [delegation()]);
  render(card(toolUse("call-old")));
  expect(screen.getByText("status unavailable")).toBeTruthy();
  expect(screen.queryByText("running")).toBeNull();
  expect(screen.queryByTitle("Cancel delegation")).toBeNull();
  await act(async () => { await Promise.resolve(); await Promise.resolve(); });
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(screen.getByText(/round-no-longer-retained/)).toHaveTextContent("Accepted");
  expect(screen.getByRole("alert")).toHaveTextContent("HTTP 404");
  expect(screen.getByRole("button", { name: "Refresh status" })).toBeTruthy();
  vi.mocked(fetch).mockResolvedValueOnce(Response.json(delegation({ work_id: "round-no-longer-retained", state: "completed" })));
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Refresh status" })));
  expect(screen.getByText("completed")).toBeTruthy();
  expect(fetch).toHaveBeenLastCalledWith(expect.stringContaining("/child/rounds/round-no-longer-retained"), expect.anything());
});

it("withdraws an exact read when leaving the parent page", async () => {
  const responses: ((response: Response) => void)[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/delegations")
    ? Response.json([]) : new Promise<Response>((resolve) => responses.push(resolve))));
  useSessionStore.setState({ activeSessionId: "parent" });
  useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
  await act(async () => { render(card()); });
  expect(responses).toHaveLength(1);
  act(() => useSessionStore.setState({ activeSessionId: "elsewhere" }));
  await act(async () => responses[0](Response.json(delegation({ state: "completed" }))));
  expect(screen.queryByText("completed")).toBeNull();
  expect(useSessionStore.getState().delegations.parent).toEqual([]);
});

it("renders the target phase without rerendering for unrelated transcript output", async () => {
  const rendered = vi.fn();
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>(() => {})));
  const store = useSessionStore.getState();
  const messages = [toolUse(), result()];
  store.setMessages("parent", messages);
  store.setDelegations("parent", [delegation({ phase: "queued_quota" })]);
  render(<Profiler id="round" onRender={rendered}>{card()}</Profiler>);
  expect(screen.getByText("Waiting for an execution slot")).toBeTruthy();
  rendered.mockClear();
  act(() => store.setMessages("parent", [...messages, { role: "assistant", type: "text", content: "other" }]));
  expect(rendered).not.toHaveBeenCalled();
  act(() => store.setDelegations("parent", [delegation({ phase: "executing" })]));
  expect(screen.queryByText("Waiting for an execution slot")).toBeNull();
  expect(screen.queryByText("Executing")).toBeNull();
  expect(screen.getAllByText("running")).toHaveLength(1);
  expect(rendered).toHaveBeenCalledTimes(1);
  act(() => handleWsMessage({ type: "delegation_delivery", session_id: "parent", delegation: delegation({ phase: "waiting_answer" }) }));
  expect(screen.getByText("Waiting for an answer")).toBeVisible();
});

it("opens the receipt's child and keeps the task brief and files readable", async () => {
  useSessionStore.setState({ sessions: [{ id: "child", agent_id: "vera-agent" } as SessionInfo] });
  useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
  useSessionStore.getState().setDelegations("parent", [delegation({ state: "completed" })]);
  render(card(toolUse(), "Vera", ["a.tsx", "b.tsx"]));
  expect(screen.getByText("“review the readme”")).toBeTruthy();
  expect(screen.getByText("files: a.tsx, b.tsx")).toBeTruthy();
  await act(async () => fireEvent.click(screen.getByTitle("Open Vera's session")));
  expect(useSessionStore.getState().activeSessionId).toBe("child");
  expect(useSessionStore.getState().activeAgentId).toBe("vera-agent");
});

it("accepts a completed round after its polling success while another list read overlaps", async () => {
  const replies = stubPendingReads();
  useSessionStore.getState().setMessages("parent", [toolUse(), result()]);
  useSessionStore.getState().setDelegations("parent", [delegation()]);
  render(card());
  const reconnected = refreshDelegations("parent");
  await act(async () => replies[0](Response.json([delegation()])));
  await act(async () => {
    replies[1](Response.json([delegation({ state: "completed" })]));
    await reconnected.done;
  });
  expect(screen.getByText("completed")).toBeTruthy();
  expect(screen.queryByTitle("Cancel delegation")).toBeNull();
});
