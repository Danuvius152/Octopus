import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { WikiJobCards } from "./WikiJobCards";
import { useSessionStore } from "../stores/sessionStore";
import { wikiJob } from "../lib/wikiJobs.fixture";
import { deferred } from "../test-support/deferred";
import { applySessionSnapshot, loadSessionSnapshot } from "../lib/hydrateSession";

function MountedChat() {
  const view = useSessionStore((state) => state.mainView);
  return <div hidden={view !== "chat"}><WikiJobCards sessionId="original" /></div>;
}
async function navigate(mainView: "chat" | "schedules") {
  await act(async () => useSessionStore.setState({ mainView }));
}
const page = () => Array.from({ length: 30 }, (_, index) => wikiJob({ job_id: `job-${index}`, status: "completed" }));

beforeEach(() => {
  useSessionStore.setState(useSessionStore.getInitialState(), true);
  useSessionStore.setState({ token: "token-a", activeSessionId: "original", dispatchGeneration: "service-a", connected: true });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it.each(["archived", "live"])("waits for the first %s session snapshot before accepting an explicit Wiki control", async (kind) => {
  useSessionStore.setState({ dispatchGeneration: null });
  const snapshot = deferred<Response>();
  const card = wikiJob({ status: "cancelled", settlement_phase: "confirmed" });
  const ids: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes("?view=browser")) return snapshot.promise;
    if (init?.method === "POST") {
      ids.push(JSON.parse(String(init.body)).operation_id);
      if (ids.length === 1) throw new TypeError("lost response");
      return Response.json({});
    }
    if (!url.includes("/details")) return Response.json([card]);
    return Response.json({ ...card, current_attempt: 1, attempts: [1], items: [], outputs: [], next_offset: null,
      actions: { verify: true, retry: false, readmit: false, blocked_reason: null } });
  }));
  const opening = loadSessionSnapshot("original");
  render(<MountedChat />);
  fireEvent.click(await screen.findByText("Task details"));
  const label = "Verify saved result and index";
  const verify = await screen.findByText(label);
  await act(async () => { fireEvent.click(verify); });
  expect(ids).toHaveLength(0);
  expect(verify).toBeDisabled();
  await act(async () => {
    const session = kind === "archived" ? { archived: true } : { active_attempt: null, dispatch_state: {
      generation: "G", revision: 1, paused: false, active_request_id: null, active_operation: null, items: [],
    } };
    snapshot.resolve(Response.json({ id: "original", ...session, messages: [], context_state: null, context_generation: "G" }));
    await opening;
  });
  expect(screen.getByText(label)).toBeEnabled();
  expect(ids).toHaveLength(0);
  fireEvent.click(screen.getByText(label));
  await screen.findByText("lost response");
  fireEvent.click(screen.getByText(label));
  await screen.findByText("Verification request accepted for attempt 1.");
  expect(ids).toEqual([expect.any(String), ids[0]]);
});

it.each(["body", "failure"])("retires the old confirmation GET on an archived service change before its late %s", async (phase) => {
  useSessionStore.setState({ dispatchGeneration: null });
  const archive = (generation: string) => applySessionSnapshot("original", {
    archived: true, messages: [], context_state: null, context_generation: generation,
  });
  archive("G");
  const oldHeaders = deferred<Response>();
  const oldBody = deferred<unknown>();
  const newDetail = deferred<Response>();
  const card = wikiJob({ status: "cancelled", settlement_phase: "confirmed" });
  const detail = (error: string) => Response.json({ ...card, current_attempt: 1, attempts: [1], error,
    items: [], outputs: [], next_offset: null, actions: { verify: true, retry: false, readmit: false, blocked_reason: null } });
  let posts = 0, lists = 0, details = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") { posts++; return Response.json({}); }
    if (url.includes("/details")) return ++details === 1 ? detail("G evidence") : newDetail.promise;
    if (++lists === 2) return phase === "failure" ? oldHeaders.promise : { ok: true, json: () => oldBody.promise };
    return Response.json([card]);
  }));
  render(<MountedChat />);
  fireEvent.click(await screen.findByText("Task details"));
  const label = "Verify saved result and index";
  fireEvent.click(await screen.findByText(label));
  await screen.findByText("Verification request accepted for attempt 1.");
  expect(lists).toBe(2);
  await act(async () => { archive("H"); });
  await act(async () => {
    if (phase === "failure") oldHeaders.resolve(new Response("late failure", { status: 503 }));
    else oldBody.resolve([{ ...card, state_version: 99, status: "failed" }]);
  });
  expect(screen.queryByText(/State refresh failed/)).toBeNull();
  expect(screen.getByText("Wiki maintenance · Cancelled")).toBeTruthy();
  expect(screen.queryByText("G evidence")).toBeNull();
  expect(screen.queryByText(/request accepted/)).toBeNull();
  expect([posts, lists, details]).toEqual([1, 3, 2]);
  await act(async () => newDetail.resolve(detail("H evidence")));
  expect(screen.getByText("H evidence")).toBeTruthy();
  expect(screen.getByText(label)).toBeEnabled();
  expect(posts).toBe(1);
});

it("rebuilds pagination after leaving the still-mounted chat during a page read", async () => {
  const old = deferred<Response>();
  let pages = 0;
  let firstPages = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (new URL(url).searchParams.get("offset") === "30") {
      pages++;
      return pages === 1 ? old.promise : Response.json([wikiJob({ job_id: "older", status: "completed" })]);
    }
    firstPages++;
    return Response.json(page());
  }));
  render(<MountedChat />);
  fireEvent.click(await screen.findByRole("button", { name: "More maintenance tasks" }));
  await waitFor(() => expect(pages).toBe(1));
  await navigate("schedules");
  const hiddenRequests = firstPages;
  await navigate("chat");
  await waitFor(() => expect(firstPages).toBeGreaterThan(hiddenRequests));
  const more = await screen.findByRole("button", { name: "More maintenance tasks" });
  expect(more).toBeEnabled();
  fireEvent.click(more);
  await screen.findByRole("button", { name: "Completed maintenance (31 loaded)" });
  await act(async () => old.resolve(Response.json([wikiJob({ job_id: "late", status: "completed" })])));
  expect(useSessionStore.getState().wikiJobs.original.some((card) => card.job_id === "late")).toBe(false);
  expect(pages).toBe(2);
});

it("restores pagination from the count returned by a manual recovery", async () => {
  let first = true;
  const offsets: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    const offset = new URL(url).searchParams.get("offset")!;
    offsets.push(offset);
    if (first) { first = false; return Response.json({}, { status: 503 }); }
    return Response.json(offset === "30" ? [wikiJob({ job_id: "older", status: "completed" })] : page());
  }));
  render(<MountedChat />);
  fireEvent.click(await screen.findByRole("button", { name: "Refresh task state" }));
  fireEvent.click(await screen.findByRole("button", { name: "More maintenance tasks" }));
  await screen.findByRole("button", { name: "Completed maintenance (31 loaded)" });
  expect(offsets).toEqual(["0", "0", "30"]);
});

it("reopens a stalled detail observation after the mounted chat becomes visible", async () => {
  const old = deferred<Response>();
  const card = wikiJob();
  let details = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (!url.includes("/details")) return Response.json([card]);
    if (++details === 1) return old.promise;
    return Response.json({ job_id: card.job_id, vault_id: card.vault_id, state_version: 1,
      attempt: 1, current_attempt: 1, attempts: [1], status: "running", settlement_phase: "none",
      error: "Original evidence", items: [], outputs: [], next_offset: null,
      actions: { verify: true, retry: false, readmit: false, blocked_reason: null } });
  }));
  render(<MountedChat />);
  fireEvent.click(await screen.findByRole("button", { name: "Task details" }));
  await waitFor(() => expect(details).toBe(1));
  await navigate("schedules");
  expect(details).toBe(1);
  await navigate("chat");
  await screen.findByText("Original evidence");
  expect(screen.getByRole("button", { name: "Verify saved result and index" })).toBeEnabled();
  await act(async () => old.resolve(Response.json({ detail: "old unavailable" }, { status: 404 })));
  expect(screen.getByRole("dialog")).toBeTruthy();
  expect(details).toBe(2);
});

it.each(["hidden", "returned"])("retires original POST feedback when it returns while %s, without replay", async (timing) => {
  const post = deferred<Response>();
  const card = wikiJob();
  let posts = 0;
  let reads = 0;
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === "POST") { posts++; return post.promise; }
    reads++;
    return Response.json([card]);
  }));
  render(<MountedChat />);
  const cancel = await screen.findByRole("button", { name: "Cancel maintenance" });
  fireEvent.click(cancel);
  await waitFor(() => expect(posts).toBe(1));
  await navigate("schedules");
  if (timing === "hidden") await act(async () => post.resolve(Response.json({}, { status: 403 })));
  await navigate("chat");
  await waitFor(() => expect(screen.getByRole("button", { name: "Cancel maintenance" })).toBeEnabled());
  const currentReads = reads;
  if (timing === "returned") await act(async () => post.resolve(Response.json({}, { status: 403 })));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(posts).toBe(1);
  expect(reads).toBe(currentReads);
});

it.each(["before", "hidden", "returned", "unconfirmed"])("keeps cancellation separate from failed reads across navigation (%s)", async (timing) => {
  const card = wikiJob();
  const post = deferred<Response>();
  const ids: string[] = [];
  let reads = 0;
  let recovered = false;
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      ids.push(JSON.parse(String(init.body)).operation_id);
      return post.promise;
    }
    reads++;
    return ids.length && !recovered ? Response.json({}, { status: 503 }) : Response.json([card]);
  }));
  render(<MountedChat />);
  const label = "Cancel maintenance";
  fireEvent.click(await screen.findByText(label));
  const settle = () => act(async () => post.resolve(Response.json({}, { status: timing === "unconfirmed" ? 503 : 200 })));
  const early = timing === "before" || timing === "unconfirmed";
  if (early) await settle();
  await navigate("schedules");
  if (timing === "hidden") await settle();
  await navigate("chat");
  await screen.findByText(/State refresh failed:.*503/);
  if (timing === "returned") await settle();
  expect(reads).toBe(early ? 3 : 2);
  expect(screen.queryByText(/Cancellation request accepted/)).toBeNull();
  const cancel = screen.getByRole("button", { name: label });
  await act(async () => { fireEvent.click(cancel); });
  if (timing === "unconfirmed") {
    expect(ids).toEqual([expect.any(String), ids[0]]);
    return;
  }
  expect(ids).toHaveLength(1);
  expect(cancel).toBeDisabled();
  recovered = true;
  fireEvent.click(screen.getByText("Refresh task state"));
  await waitFor(() => expect(cancel).toBeEnabled());
  expect(ids).toHaveLength(1);
  expect(reads).toBe(early ? 4 : 3);
});

it.each(["unavailable", undefined] as const)("does not confirm cancellation with current_state %s followed by an older page", async (current_state) => {
  const card = wikiJob();
  const older = deferred<Response>();
  const first = [card, ...page().filter((job) => job.job_id !== card.job_id)];
  let posts = 0, recovered = false, pages = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") { posts++; return Response.json({}); }
    if (new URL(url).searchParams.get("offset") === "30") { pages++; return older.promise; }
    if (!posts || recovered) return Response.json(first);
    return Response.json([{ ...card, current_state }]);
  }));
  render(<MountedChat />);
  fireEvent.click(await screen.findByText("More maintenance tasks"));
  expect(pages).toBe(1);
  await act(async () => { fireEvent.click(screen.getByText("Cancel maintenance")); });
  expect(screen.getByText("Cancellation request accepted for attempt 1.")).toBeTruthy();
  await act(async () => older.resolve(Response.json([card])));
  const cancel = screen.queryByText("Cancel maintenance");
  if (cancel) await act(async () => { fireEvent.click(cancel); });
  expect(posts).toBe(1);
  if (current_state === "unavailable") expect(screen.getByText("Wiki maintenance · Current state unavailable")).toBeTruthy();
  else expect(cancel).toBeDisabled();
  recovered = true;
  fireEvent.click(screen.getByText("Refresh task state"));
  await waitFor(() => expect(screen.queryByText("Refresh task state")).toBeNull());
  expect(screen.getByText("Cancel maintenance")).toBeEnabled();
  expect(posts).toBe(1);
});

it("keeps a newer detail attempt pending until the list catches up", async () => {
  const old = wikiJob({ status: "completed_with_attention" });
  const current = { ...old, attempt: 2, state_version: 2 };
  const attempts: number[] = [];
  let list: typeof old | null = old;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      attempts.push(JSON.parse(String(init.body)).expected_attempt);
      return Response.json({});
    }
    if (url.includes("/details")) return Response.json({ ...current, attempt: Number(new URL(url).searchParams.get("attempt")),
      current_attempt: 2, attempts: [1, 2], items: [], outputs: [], next_offset: null,
      actions: { verify: true, retry: false, readmit: false, blocked_reason: null } });
    return list ? Response.json([list]) : Response.json({}, { status: 503 });
  }));
  render(<MountedChat />);
  fireEvent.click(await screen.findByText("Task details"));
  fireEvent.change(await screen.findByLabelText("Maintenance attempt"), { target: { value: "2" } });
  const verify = await screen.findByText("Verify saved result and index");
  list = null;
  fireEvent.click(verify);
  await screen.findByText(/State refresh failed:.*503/);
  fireEvent.click(verify);
  expect(attempts).toEqual([2]);
  expect(verify).toBeDisabled();
  list = old;
  fireEvent.click(screen.getByText("Refresh task state"));
  await screen.findByText(/Could not confirm the current Wiki task/);
  expect(verify).toBeDisabled();
  list = current;
  fireEvent.click(screen.getByText("Refresh task state"));
  await waitFor(() => expect(verify).toBeEnabled());
  expect(attempts).toEqual([2]);
});

it("shares accepted cancellation across subscribers while reads fail", async () => {
  const other = wikiJob({ subscriber_id: "subscriber-2" });
  useSessionStore.getState().mergeWikiJobs("other", [other]);
  let posts = 0, recovered = false;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") { posts++; return Response.json({}); }
    if (posts && !recovered) return Response.json({}, { status: 503 });
    return Response.json([url.includes("/other/") ? other : wikiJob()]);
  }));
  const view = render(<WikiJobCards sessionId="original" />);
  fireEvent.click(await screen.findByText("Cancel maintenance"));
  await screen.findByText(/State refresh failed:.*503/);
  await act(async () => {
    useSessionStore.setState({ activeSessionId: "other" });
    view.rerender(<WikiJobCards sessionId="other" />);
  });
  await screen.findByText(/State refresh failed:.*503/);
  const cancel = screen.getByText("Cancel maintenance");
  fireEvent.click(cancel);
  expect(posts).toBe(1);
  expect(cancel).toBeDisabled();
  expect(screen.queryByText(/Cancellation request accepted/)).toBeNull();
  recovered = true;
  fireEvent.click(screen.getByText("Refresh task state"));
  await waitFor(() => expect(cancel).toBeEnabled());
  // The second subscriber's GET cannot validate the first subscriber's stale controls.
  recovered = false;
  await act(async () => {
    useSessionStore.setState({ activeSessionId: "original" });
    view.rerender(<WikiJobCards sessionId="original" />);
  });
  expect(screen.getByText("Cancel maintenance")).toBeDisabled();
  fireEvent.click(screen.getByText("Cancel maintenance"));
  expect(posts).toBe(1);
});

it("waits for the accepted task across dialog remounts even if its exact GET is empty", async () => {
  const card = wikiJob({ status: "completed_with_attention" });
  const pending = deferred<Response>();
  let posts = 0, details = 0, found = true;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") { posts++; return Response.json({}); }
    if (url.includes("/details")) {
      details++;
      return Response.json({ ...card, current_attempt: 1, attempts: [1], items: [], outputs: [], next_offset: null,
        actions: { verify: true, retry: false, readmit: false, blocked_reason: null } });
    }
    if (!found && !url.includes("job_id")) return pending.promise;
    return Response.json(found ? [card] : []);
  }));
  render(<MountedChat />);
  const label = "Verify saved result and index";
  fireEvent.click(await screen.findByText("Task details"));
  found = false;
  fireEvent.click(await screen.findByText(label));
  await screen.findByText(/Verification request accepted/);
  fireEvent.click(screen.getByText("Close details"));
  fireEvent.click(screen.getByText("Task details"));
  await act(async () => pending.resolve(Response.json([])));
  expect([posts, details]).toEqual([1, 1]);
  expect(screen.queryByText(label)).toBeNull();
  found = true;
  fireEvent.click(screen.getByText("Refresh task state"));
  expect(await screen.findByText(label)).toBeEnabled();
  expect([posts, details]).toEqual([1, 2]);
});

it("keeps the newer cancellation busy when the old attempt finishes", async () => {
  const old = deferred<Response>();
  const next = deferred<Response>();
  const ids: string[] = [];
  let reads = 0;
  let card = wikiJob();
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      ids.push(JSON.parse(String(init.body)).operation_id);
      return ids.length === 1 ? old.promise : next.promise;
    }
    reads++;
    return Response.json([card]);
  }));
  render(<MountedChat />);
  const button = await screen.findByText("Cancel maintenance");
  fireEvent.click(button);
  card = wikiJob({ attempt: 2, state_version: 2 });
  await act(async () => useSessionStore.getState().mergeWikiJobs("original", [card]));
  expect(button).toBeEnabled();
  fireEvent.click(button);
  expect(ids).toEqual([expect.any(String), expect.any(String)]);
  expect(ids[0]).not.toBe(ids[1]);
  const before = reads;
  await act(async () => old.resolve(Response.json({})));
  expect(reads).toBe(before);
  expect(screen.queryByRole("status")).toBeNull();
  expect(screen.queryByText("Refresh task state")).toBeNull();
  expect(button).toBeDisabled();
  await act(async () => next.resolve(Response.json({})));
  expect(screen.getByText("Cancellation request accepted for attempt 2.")).toBeTruthy();
  expect(button).toBeEnabled();
});

it("does not replace an accepted newer attempt with a late older cancellation", async () => {
  const old = deferred<Response>();
  const attempts: number[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      attempts.push(JSON.parse(String(init.body)).expected_attempt);
      return attempts.length === 1 ? old.promise : Response.json({});
    }
    return attempts.length ? Response.json({}, { status: 503 }) : Response.json([wikiJob()]);
  }));
  render(<MountedChat />);
  const button = await screen.findByText("Cancel maintenance");
  fireEvent.click(button);
  await act(async () => useSessionStore.getState().mergeWikiJobs("original", [wikiJob({ attempt: 2, state_version: 2 })]));
  fireEvent.click(button);
  await screen.findByText(/State refresh failed:.*503/);
  await act(async () => old.resolve(Response.json({})));
  expect(screen.getByText("Cancellation request accepted for attempt 2.")).toBeTruthy();
  expect(button).toBeDisabled();
  fireEvent.click(button);
  expect(attempts).toEqual([1, 2]);
});

it("settles a shared verification even if the reopened dialog loses the retry response", async () => {
  const original = deferred<Response>();
  const retry = deferred<Response>();
  const card = wikiJob({ status: "completed_with_attention" });
  const ids: string[] = [];
  let reads = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      ids.push(JSON.parse(String(init.body)).operation_id);
      if (ids.length === 1) return original.promise;
      if (ids.length === 2) return retry.promise;
      return Response.json({});
    }
    reads++;
    if (!url.includes("/details")) return Response.json([card]);
    return Response.json({ ...card, current_attempt: 1, attempts: [1], items: [], outputs: [], next_offset: null,
      actions: { verify: true, retry: false, readmit: false, blocked_reason: null } });
  }));
  render(<MountedChat />);
  const label = "Verify saved result and index";
  for (let n = 0; n < 2; n++) {
    fireEvent.click(await screen.findByText("Task details"));
    const verify = await screen.findByText(label);
    await waitFor(() => expect(verify).toBeEnabled());
    expect(ids).toHaveLength(n);
    fireEvent.click(verify);
    if (!n) fireEvent.click(screen.getByText("Close details"));
  }
  const before = reads;
  await act(async () => original.resolve(Response.json({ id: card.job_id, attempt: 2 })));
  expect(reads).toBe(before);
  expect(screen.getByText(label)).toBeDisabled();
  expect(screen.queryByRole("status")).toBeNull();
  await act(async () => retry.reject(new TypeError("lost response")));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByText("Verification request accepted for attempt 1.")).toBeTruthy();
  expect(ids).toEqual([expect.any(String), ids[0]]);
  expect(reads).toBe(before + 2);
  await act(async () => { fireEvent.click(screen.getByText(label)); });
  expect(ids).toHaveLength(3);
  expect(ids[2]).not.toBe(ids[0]);
});

it.each([200, 503])("settles a late HTTP %s after navigation without reviving the original view", async (status) => {
  const post = deferred<Response>();
  const card = wikiJob({ status: "completed_with_attention" });
  const controls: Record<string, unknown>[] = [];
  let reads = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      controls.push(JSON.parse(String(init.body)));
      return controls.length === 1 ? post.promise : Response.json({});
    }
    reads++;
    if (!url.includes("/details")) return Response.json([card]);
    return Response.json({ job_id: card.job_id, vault_id: card.vault_id, state_version: 1,
      attempt: 1, current_attempt: 1, attempts: [1], status: card.status, settlement_phase: "none",
      error: "Original evidence", items: [], outputs: [], next_offset: null,
      actions: { verify: true, retry: false, readmit: false, blocked_reason: null } });
  }));
  render(<MountedChat />);
  fireEvent.click(await screen.findByRole("button", { name: "Task details" }));
  const label = "Verify saved result and index";
  const verify = await screen.findByRole("button", { name: label });
  await waitFor(() => expect(verify).toBeEnabled());
  fireEvent.click(verify);
  await waitFor(() => expect(controls).toHaveLength(1));
  await navigate("schedules");
  await navigate("chat");
  await waitFor(() => expect(screen.getByRole("button", { name: label })).toBeEnabled());
  const currentReads = reads;
  await act(async () => post.resolve(Response.json({}, { status })));
  expect(screen.queryByText("Verification request accepted for attempt 1.")).toBeNull();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(controls).toHaveLength(1);
  expect(reads).toBe(currentReads);
  if (status === 200) {
    expect(screen.getByRole("button", { name: label })).toBeDisabled();
    fireEvent.click(screen.getByText("Refresh task state"));
    await waitFor(() => expect(screen.getByRole("button", { name: label })).toBeEnabled());
    expect(controls).toHaveLength(1);
    expect(reads).toBe(currentReads + 2);
  }
  fireEvent.click(screen.getByRole("button", { name: label }));
  await screen.findByText("Verification request accepted for attempt 1.");
  expect(controls).toHaveLength(2);
  expect(controls[0].operation_id).toEqual(expect.any(String));
  if (status === 200) expect(controls[1].operation_id).not.toBe(controls[0].operation_id);
  else expect(controls[1]).toEqual(controls[0]);
});
