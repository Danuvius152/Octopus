import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useSessionStore, type Delegation, type SessionInfo } from "../stores/sessionStore";
import { sessions } from "./sessionList";
import { handleWsMessage } from "../hooks/useWebSocket";
import { delegationControlFinished, observeDelegations, refreshDelegations, watchDelegation } from "./delegationReads";

import { deferred as pendingResponse } from "../test-support/deferred";

const deferred = pendingResponse<Response>;
const round = (work_id = "original", state: Delegation["state"] = "running"): Delegation => ({
  delegation_id: "child", work_id, state, parent_session_id: "parent",
    sub_session_id: "child", target_agent_id: "agent", target_agent_name: "Helper", request: "Work",
    created_at: "now", finished_at: null, error: null,
});
beforeEach(() => {
  useSessionStore.setState(useSessionStore.getInitialState(), true);
  useSessionStore.setState({ token: "test", dispatchGeneration: "service" });
  useSessionStore.getState().setDelegations("parent", [round()]);
});
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });

it.each(["list", "exact"])("accepts an older %s terminal over a newer running observation", async (kind) => {
  const held = deferred();
  vi.stubGlobal("fetch", vi.fn().mockReturnValueOnce(held.promise)
    .mockResolvedValueOnce(Response.json([{ ...round(), phase: "executing" }])));
  const older = kind === "list" ? observeDelegations("parent") : refreshDelegations("parent", round());
  await refreshDelegations("parent").done;
  const terminal = round("original", "completed");
  held.resolve(Response.json(kind === "list" ? [terminal] : terminal));
  await older.done;
  expect(useSessionStore.getState().delegations.parent).toEqual([terminal]);
});

it("prevents a late terminal from resurrecting a round after an exact 404", async () => {
  const held = deferred();
  vi.stubGlobal("fetch", vi.fn().mockReturnValueOnce(held.promise)
    .mockResolvedValueOnce(new Response(null, { status: 404 })));
  const older = observeDelegations("parent");
  await refreshDelegations("parent", round()).done.catch(() => null);
  held.resolve(Response.json([round("original", "completed")]));
  await older.done;
  expect(useSessionStore.getState().delegations.parent).toEqual([]);
});

it.each([true, false])("shares explicit exact reads without list availability (cached=%s)", async (cached) => {
  if (!cached) useSessionStore.getState().setDelegations("parent", []);
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/rounds/original")
    ? Response.json(round("original", "completed")) : new Response(null, { status: 503 })));
  const reads = [refreshDelegations("parent", round()), refreshDelegations("parent", round())];
  await Promise.all(reads.map((r) => r.done));
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(useSessionStore.getState().delegations.parent[0].state).toBe("completed");
});

it("shares confirmations only on the same side of a cancellation", async () => {
  const held = deferred();
  vi.stubGlobal("fetch", vi.fn().mockReturnValueOnce(held.promise)
    .mockResolvedValueOnce(Response.json(round("original", "cancelled"))));
  const earlier = refreshDelegations("parent", round());
  delegationControlFinished("parent", round());
  const confirmations = [refreshDelegations("parent", round()), refreshDelegations("parent", round())];
  expect(fetch).toHaveBeenCalledTimes(2);
  await Promise.all(confirmations.map((read) => read.done));
  held.resolve(Response.json(round()));
  await earlier.done;
  expect(useSessionStore.getState().delegations.parent[0].state).toBe("cancelled");
});

it("expires unobserved terminal rows outside the server window", async () => {
  const rows = Array.from({ length: 26 }, (_, i) => round(String(i), "completed"));
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json(rows.slice(1)))
    .mockResolvedValueOnce(Response.json(rows.slice(0, 25))));
  await observeDelegations("parent").done;
  await observeDelegations("parent").done;
  expect(useSessionStore.getState().delegations.parent).toEqual(rows.slice(0, 25));
});

it.each([true, false])("keeps exact terminal and delivery across a window omission (list started first=%s)", async (listFirst) => {
  const held = deferred();
  const final = { ...round("original", "completed"), terminal_disposition: "accepted" };
  vi.stubGlobal("fetch", vi.fn().mockReturnValueOnce(held.promise).mockResolvedValueOnce(Response.json(listFirst ? final : [])));
  const older = listFirst ? observeDelegations("parent") : refreshDelegations("parent", round());
  const newer = listFirst ? refreshDelegations("parent", round()) : observeDelegations("parent");
  await newer.done;
  held.resolve(Response.json(listFirst ? [] : final));
  await older.done;
  expect(useSessionStore.getState().delegationWindow.parent).toEqual([]);
  expect(useSessionStore.getState().delegations.parent).toEqual([final]);
});

it.each([false, true])("shares automatic and manual exact reads unless a control settled (control=%s)", async (control) => {
  vi.useFakeTimers();
  const held = deferred();
  const final = round("original", "completed");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json([]))
    .mockReturnValueOnce(held.promise).mockResolvedValueOnce(Response.json(final)));
  const observer = watchDelegation("parent", round(), vi.fn());
  await vi.advanceTimersByTimeAsync(0);
  expect(fetch).toHaveBeenCalledTimes(2);
  if (control) delegationControlFinished("parent", round());
  const manual = refreshDelegations("parent", round());
  try {
    expect(fetch).toHaveBeenCalledTimes(control ? 3 : 2);
    if (!control) held.resolve(Response.json(final));
    await expect(manual.done).resolves.toEqual([final]);
    await expect(observer.done).resolves.toEqual([final]);
  } finally {
    held.resolve(Response.json(round()));
    observer.cancel();
    manual.cancel();
    await vi.advanceTimersByTimeAsync(0);
  }
});

it("rejects malformed HTTP phases and accepts later updates to that work", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json([{ ...round(), phase: "constructor" }]))
    .mockResolvedValueOnce(Response.json({ ...round(), phase: [] }))
    .mockResolvedValueOnce(Response.json({ ...round(), phase: "executing" })));
  await expect(observeDelegations("parent").done).rejects.toThrow();
  await expect(refreshDelegations("parent", round()).done).rejects.toThrow();
  await refreshDelegations("parent", round()).done;
  expect(useSessionStore.getState().delegations.parent[0].phase).toBe("executing");
});

it("shares a missing round query, keeps the continuation and follows the original to terminal", async () => {
  vi.useFakeTimers();
  let exact = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/delegations")) return Response.json([round("next")]);
    expect(url).toMatch(/\/parent\/delegations\/child\/rounds\/original$/);
    return Response.json(round("original", ++exact === 1 ? "running" : "completed"));
  }));
  const readers = [watchDelegation("parent", round(), vi.fn()), watchDelegation("parent", round(), vi.fn())];
  try {
    await vi.advanceTimersByTimeAsync(0);
    expect(exact).toBe(1);
    expect(useSessionStore.getState().delegations.parent).toEqual(expect.arrayContaining([round(), round("next")]));
    await vi.advanceTimersByTimeAsync(12000);
    expect(exact).toBe(2);
    expect(useSessionStore.getState().delegations.parent).toEqual(expect.arrayContaining([
      round("original", "completed"), round("next"),
    ]));
    await Promise.all(readers.map((reader) => reader.done));
  } finally { readers.forEach((reader) => reader.cancel()); }
});

it("keeps the list newest first after reading an older receipt", async () => {
  vi.useFakeTimers();
  const older = { ...round("original", "completed"), created_at: "2026-01-01" };
  const newer = { ...round("next"), created_at: "2026-01-02" };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/delegations")
    ? Response.json([newer]) : Response.json(older)));
  const observer = watchDelegation("parent", round(), vi.fn());
  try {
    await vi.advanceTimersByTimeAsync(0);
    expect(useSessionStore.getState().delegations.parent).toEqual([newer, older]);
  } finally { observer.cancel(); }
});

it("pauses a failing exact read after three attempts despite successful lists", async () => {
  vi.useFakeTimers();
  const status = vi.fn();
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/delegations")
    ? Response.json([round("next")]) : Response.json({}, { status: 503 })));
  const observer = watchDelegation("parent", round(), status);
  try {
    await vi.advanceTimersByTimeAsync(20000);
    expect(fetch).toHaveBeenCalledTimes(6);
    expect(status).toHaveBeenLastCalledWith(expect.stringContaining("HTTP 503"));
    expect(useSessionStore.getState().delegations.parent).toContainEqual(round());
  } finally { observer.cancel(); }
});

it.each(["ws", "list", "service", "account", "connection", "exit"] as const)(
  "does not let a late exact read overwrite a newer %s observation", async (change) => {
    vi.useFakeTimers();
    const held = deferred();
    const source = { socket: {}, accountGeneration: useSessionStore.getState().accountGeneration };
    const fresh = { ...round("original", "completed"), terminal_disposition: "accepted" as const };
    let lists = 0;
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (url.endsWith("/delegations")) return Response.json(++lists === 1 ? [] : [fresh]);
      if (url.endsWith("/rounds/original")) return held.promise;
      return Response.json([]);
    }));
    const reader = watchDelegation("parent", round(), vi.fn());
    try {
      await vi.advanceTimersByTimeAsync(0);
      expect(fetch).toHaveBeenCalledTimes(2);
      if (change === "list") await refreshDelegations("parent").done;
      else if (change === "ws") handleWsMessage({ type: "delegation_delivery", session_id: "parent", delegation: fresh });
      else if (change === "service") useSessionStore.setState({ dispatchGeneration: "new" });
      else if (change === "account") useSessionStore.getState().setToken("other");
      else if (change === "connection") sessions.connect(source);
      else reader.cancel();
      held.resolve(Response.json({ ...fresh, terminal_disposition: "unknown", terminal_delivery_error: "late" }));
      await vi.advanceTimersByTimeAsync(0);
      const row = useSessionStore.getState().delegations.parent?.[0];
      expect(row?.terminal_delivery_error).not.toBe("late");
      if (change === "list" || change === "ws") expect(row).toEqual(fresh);
    } finally { reader.cancel(); if (change === "connection") sessions.disconnect(source); }
  });

it.each(["running", "completed", "failed", "cancelled", "interrupted"] as const)("accepts the %s HTTP delegation state", async (state) => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([round("original", state)])));
  const read = observeDelegations("parent");
  expect(await read.done).toEqual([round("original", state)]);
});

it.each(["invented", "toString", null, 3])("rejects an invalid HTTP delegation state %s", async (state) => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([{ ...round(), state }])));
  await expect(observeDelegations("parent").done).rejects.toThrow("Could not read delegations.");
  expect(useSessionStore.getState().delegations.parent[0].state).toBe("running");
});

it("replaces an aborted ordinary flight while a forced read keeps the coordinator alive without spending failure budget", async () => {
  vi.useFakeTimers();
  const held = new Map<number, ReturnType<typeof deferred>>();
  let calls = 0;
  vi.stubGlobal("fetch", vi.fn((_url, init) => {
    const call = ++calls;
    if (call === 1 || call === 4) return Promise.resolve(Response.json({}, { status: 503 }));
    const response = deferred(); held.set(call, response);
    init.signal.addEventListener("abort", () => response.reject(new DOMException("No readers", "AbortError")), { once: true });
    return response.promise;
  }));
  const old = watchDelegation("parent", round(), () => {});
  await vi.advanceTimersByTimeAsync(2000);
  expect(calls).toBe(2);
  const forced = refreshDelegations("parent");
  old.cancel();
  const status = vi.fn();
  const next = watchDelegation("parent", round(), status);
  try {
    expect(calls).toBe(4);
    await vi.advanceTimersByTimeAsync(2000);
    expect(calls).toBe(5); // One network failure + one network failure; abort is not a third failure.
    expect(status).not.toHaveBeenCalledWith(expect.any(String));
    held.get(5)!.resolve(Response.json([round("original", "completed")]));
    await vi.advanceTimersByTimeAsync(0);
    expect(useSessionStore.getState().delegations.parent[0].state).toBe("completed");
  } finally { old.cancel(); forced.cancel(); next.cancel(); }
});

it("starts a new target observation instead of joining a retired target's old request", async () => {
  const old = deferred(), fresh = deferred();
  vi.stubGlobal("fetch", vi.fn().mockReturnValueOnce(old.promise).mockReturnValueOnce(fresh.promise));
  useSessionStore.setState({ sessions: [{ id: "parent", name: "Parent" } as SessionInfo] });
  const beforeArchive = observeDelegations("parent");
  sessions.archive("parent");
  const afterArchive = observeDelegations("parent");
  try {
    expect(fetch).toHaveBeenCalledTimes(2);
    fresh.resolve(Response.json([round("new-observation", "completed")]));
    await afterArchive.done;
    old.resolve(Response.json([round("retired-observation", "completed")]));
    expect(await beforeArchive.done).toBeNull();
    expect(useSessionStore.getState().delegations.parent.map((row) => row.work_id)).toEqual(["new-observation"]);
  } finally { beforeArchive.cancel(); afterArchive.cancel(); }
});

it("retires an exhausted observation before its aborted confirmation settles", async () => {
  vi.useFakeTimers();
  const held = [deferred(), deferred()];
  let calls = 0;
  vi.stubGlobal("fetch", vi.fn(() => {
    calls++;
    return calls <= 3 ? Promise.resolve(Response.json({}, { status: 503 })) : held[calls - 4].promise;
  }));
  const status = vi.fn();
  const previous = watchDelegation("parent", round(), status);
  await vi.advanceTimersByTimeAsync(4000);
  expect(calls).toBe(3);
  expect(status).toHaveBeenLastCalledWith(expect.stringContaining("HTTP 503"));
  const confirmation = refreshDelegations("parent");
  previous.cancel(); confirmation.cancel();
  const next = watchDelegation("parent", round(), () => {});
  try {
    expect(calls).toBe(5);
    held[0].resolve(Response.json({}, { status: 503 }));
    await confirmation.done;
    const join = observeDelegations("parent");
    expect(calls).toBe(5);
    held[1].resolve(Response.json([round()]));
    await join.done;
    expect(useSessionStore.getState().delegations.parent[0].state).toBe("running");
  } finally { next.cancel(); }
});

it("does not lend a retired target's exhausted budget to a new target observation", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({}, { status: 503 })));
  useSessionStore.setState({ sessions: [{ id: "parent", name: "Parent" } as SessionInfo] });
  const previous = watchDelegation("parent", round(), () => {});
  await vi.advanceTimersByTimeAsync(4000);
  expect(fetch).toHaveBeenCalledTimes(3);
  sessions.archive("parent");
  const next = watchDelegation("parent", round(), () => {});
  try { expect(fetch).toHaveBeenCalledTimes(4); }
  finally { previous.cancel(); next.cancel(); }
});

it.each([false, true])("merges overlapping successful round reads when completed returns first=%s", async (completedFirst) => {
  const first = deferred(), second = deferred();
  vi.stubGlobal("fetch", vi.fn().mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise));
  const a = observeDelegations("parent"), b = refreshDelegations("parent");
  if (completedFirst) {
    second.resolve(Response.json([round("original", "completed")])); await b.done;
    first.resolve(Response.json([round()])); await a.done;
  } else {
    first.resolve(Response.json([round()])); await a.done;
    second.resolve(Response.json([round("original", "completed")])); await b.done;
  }
  expect(useSessionStore.getState().delegations.parent[0].state).toBe("completed");
});

it("shares an old GET with a later consumer without borrowing its new baseline or confirmation order", async () => {
  const old = deferred(), fresh = deferred();
  vi.stubGlobal("fetch", vi.fn().mockReturnValueOnce(old.promise).mockReturnValueOnce(fresh.promise));
  const hydration = observeDelegations("parent");
  handleWsMessage({ type: "delegation_delivery", session_id: "parent", delegation: {
    ...round(), terminal_disposition: "unknown", terminal_delivery_error: "New WS fact",
  } });
  const late = watchDelegation("parent", round(), () => {});
  expect(fetch).toHaveBeenCalledTimes(1);
  const confirmation = refreshDelegations("parent");
  expect(fetch).toHaveBeenCalledTimes(2);
  fresh.resolve(Response.json([{ ...round(), terminal_delivery_error: "Fresh HTTP fact" }]));
  await confirmation.done;
  old.resolve(Response.json([{ ...round(), terminal_delivery_error: null }]));
  await hydration.done;
  expect(useSessionStore.getState().delegations.parent[0].terminal_delivery_error).toBe("Fresh HTTP fact");
  late.cancel();
});

it("keeps the original fetch baseline when a card joins after a live event", async () => {
  const response = deferred();
  vi.stubGlobal("fetch", vi.fn(() => response.promise));
  const first = observeDelegations("parent");
  handleWsMessage({ type: "delegation_delivery", session_id: "parent", delegation: {
    ...round(), terminal_delivery_error: "New live fact",
  } });
  const late = watchDelegation("parent", round(), () => {});
  response.resolve(Response.json([{ ...round(), terminal_delivery_error: null }]));
  await first.done;
  expect(useSessionStore.getState().delegations.parent[0].terminal_delivery_error).toBe("New live fact");
  late.cancel();
});

it("cancels a shared fetch only after its final consumer leaves and allows a new observation", async () => {
  const replies = [deferred(), deferred()];
  const signals: AbortSignal[] = [];
  vi.stubGlobal("fetch", vi.fn((_url, init) => {
    signals.push(init.signal);
    return replies[signals.length - 1].promise;
  }));
  const first = observeDelegations("parent"), second = observeDelegations("parent");
  first.cancel();
  expect(signals[0].aborted).toBe(false);
  second.cancel();
  expect(signals[0].aborted).toBe(true);
  const next = observeDelegations("parent");
  expect(fetch).toHaveBeenCalledTimes(2);
  replies[0].resolve(Response.json([round("retired")]));
  replies[1].resolve(Response.json([round("fresh", "completed")]));
  await Promise.all([first.done, second.done, next.done]);
  expect(useSessionStore.getState().delegations.parent.map((row) => row.work_id)).toEqual(["fresh"]);
});

it("keeps an exact round's live diagnostics and a new running work across its old list", async () => {
  const response = deferred();
  vi.stubGlobal("fetch", vi.fn(() => response.promise));
  const read = observeDelegations("parent");
  handleWsMessage({ type: "delegation_delivery", session_id: "parent", delegation: {
    ...round("original", "completed"), terminal_disposition: "unknown", terminal_delivery_error: "ACK lost",
  } });
  handleWsMessage({ type: "delegation_delivery", session_id: "parent", delegation: round("next") });
  response.resolve(Response.json([round()]));
  await read.done;
  expect(useSessionStore.getState().delegations.parent).toEqual(expect.arrayContaining([
    expect.objectContaining({ work_id: "original", state: "completed", terminal_delivery_error: "ACK lost" }),
    expect.objectContaining({ work_id: "next", state: "running" }),
  ]));
});

it.each(["cancel", "service", "account"])("does not apply a late response after %s", async (change) => {
  const response = deferred();
  vi.stubGlobal("fetch", vi.fn(() => response.promise));
  const read = observeDelegations("parent");
  if (change === "cancel") read.cancel();
  else if (change === "account") useSessionStore.getState().setToken("other");
  else useSessionStore.getState().applyDispatchState("other", { generation: "new", revision: 0, paused: false, active_request_id: null, active_operation: null, items: [] });
  response.resolve(Response.json([round("retired", "completed")]));
  await read.done;
  expect(useSessionStore.getState().delegations.parent?.some((item) => item.work_id === "retired")).toBeFalsy();
});
