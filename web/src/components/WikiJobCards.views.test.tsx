import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { WikiJobCards } from "./WikiJobCards";
import { useSessionStore } from "../stores/sessionStore";
import { wikiJob } from "../lib/wikiJobs.fixture";
import { deferred } from "../test-support/deferred";
import { handleWsMessage } from "../hooks/useWebSocket";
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
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); });

it.each([true, false])("combines hidden events on return for only the visible session (on first page: %s)", async (onPage) => {
  let version = 1;
  const fetcher = vi.fn(async (url: string) => {
    if (!onPage && version > 1 && !url.includes("job_id=")) {
      return Response.json(page().map(card => ({ ...card, job_id: "other-" + card.job_id })));
    }
    return Response.json([wikiJob({ state_version: version, scope: `Version ${version}` })]);
  });
  vi.stubGlobal("fetch", fetcher);
  render(<MountedChat />);
  await screen.findByText("Version 1");
  await navigate("schedules");
  fetcher.mockClear();
  version = 4;
  await act(async () => {
    for (const session_id of ["original", "another"]) {
      for (const state_version of [2, 4, 3]) {
        handleWsMessage({ type: "wiki_job_changed", session_id, job_id: "job-1", vault_id: "vault-1", state_version });
      }
    }
  });
  expect(fetcher).not.toHaveBeenCalled();
  await navigate("chat");
  await screen.findByText("Version 4");
  expect(fetcher).toHaveBeenCalledTimes(onPage ? 1 : 2);
  const urls = fetcher.mock.calls.map(([url]) => new URL(url));
  expect(urls.every(url => url.pathname.endsWith("/sessions/original/wiki-jobs"))).toBe(true);
  if (!onPage) expect(urls[1].searchParams.get("job_id")).toBe("job-1");
});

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
  expect(await screen.findAllByText(/lost response/)).toHaveLength(2);
  fireEvent.click(screen.getByText(label));
  expect(await screen.findAllByText("Verification request accepted for attempt 1.")).toHaveLength(2);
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
  expect(await screen.findAllByText("Verification request accepted for attempt 1.")).toHaveLength(2);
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

it.each(["card", "details"])("recovers pagination from the %s after a lost POST and a failed first page", async (source) => {
  const card = wikiJob();
  useSessionStore.getState().mergeWikiJobs("original", [card]);
  const offsets: string[] = [];
  let posts = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") { posts++; throw new TypeError("no response"); }
    if (url.includes("/details")) return Response.json({ ...card, current_attempt: 1, attempts: [1],
      items: [], outputs: [], next_offset: null, actions: {} });
    offsets.push(new URL(url).searchParams.get("offset")!);
    if (offsets.length === 1) return Response.json({}, { status: 503 });
    return Response.json(offsets.at(-1) === "30" ? [wikiJob({ job_id: "oldest", scope: "Last page" })]
      : page().map((job) => job.job_id === card.job_id ? card : job));
  }));
  render(<MountedChat />);
  await screen.findByText(/State refresh failed/);
  fireEvent.click(screen.getByText("Cancel maintenance"));
  await screen.findByText(/Acceptance is unconfirmed/);
  if (source === "details") {
    fireEvent.click(screen.getByText("Task details"));
    await screen.findByLabelText("Maintenance attempt");
  }
  const button = screen.getAllByText("Check task state").find((node) =>
    !!node.closest('[role="dialog"]') === (source === "details"));
  fireEvent.click(button!);
  fireEvent.click(await screen.findByText("More maintenance tasks"));
  await screen.findByText("Last page");
  expect(offsets).toEqual(["0", "0", "30"]);
  expect(posts).toBe(1);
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

it.each(["page", "account"])("keeps the returning %s's explicit retry bounded when the original 200 arrives first", async (away) => {
  const first = deferred<Response>();
  const ids: string[] = [];
  let reads = 0;
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method !== "POST") { reads++; return Response.json([wikiJob()]); }
    ids.push(JSON.parse(String(init.body)).operation_id);
    return ids.length === 1 ? first.promise : new Promise<Response>(() => {});
  }));
  render(<MountedChat />);
  fireEvent.click(await screen.findByText("Cancel maintenance"));
  await navigate("schedules");
  if (away === "account") {
    await act(async () => {
      useSessionStore.getState().setToken("token-b");
      useSessionStore.getState().setToken("token-a");
      useSessionStore.setState({ activeSessionId: "original", dispatchGeneration: "service-a" });
    });
  }
  await navigate("chat");
  const cancel = await screen.findByText("Cancel maintenance");
  vi.useFakeTimers();
  fireEvent.click(cancel);
  expect(ids).toHaveLength(2);
  expect(ids[0] === ids[1]).toBe(away === "page");
  const before = reads;
  await act(async () => first.resolve(Response.json({})));
  expect(screen.getByText("Submitting cancellation…")).toBeVisible();
  expect(reads).toBe(before);
  await act(async () => vi.advanceTimersByTimeAsync(30_000));
  expect(cancel).toBeEnabled();
  if (away === "page") {
    expect(screen.getByText(/Cancellation request accepted/)).toBeVisible();
    expect(reads).toBe(before + 1);
  } else {
    expect(screen.getByText(/Acceptance is unconfirmed/)).toBeVisible();
    expect(reads).toBe(before);
  }
  expect(ids).toHaveLength(2);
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

it.each(["body", "failure"])("bounds confirmation independently and replaces a stalled exact GET before late %s", async (late) => {
  const post = deferred<Response>();
  const firstPage = deferred<Response>();
  const headers = deferred<Response>();
  const body = deferred<unknown>();
  const recovery = deferred<Response>();
  const card = wikiJob();
  let posts = 0, lists = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") { posts++; return post.promise; }
    if (url.includes("/details")) return Response.json({ ...card, attempts: [1], current_attempt: 1,
      items: [], outputs: [{ receipt_id: "saved", path: "Note.md" }], next_offset: null, actions: {} });
    if (url.includes("/outputs/")) return Response.json({ view: "history", content: "Retained note", next_start: null });
    if (++lists === 1) return Response.json([card]);
    if (lists === 2) return firstPage.promise;
    if (lists === 3) return late === "failure" ? headers.promise : { ok: true, json: () => body.promise };
    return recovery.promise;
  }));
  render(<MountedChat />);
  const cancel = await screen.findByText("Cancel maintenance");
  fireEvent.click(screen.getByText("Task details"));
  await screen.findByLabelText("Maintenance attempt");
  vi.useFakeTimers();
  fireEvent.click(cancel);
  await act(async () => vi.advanceTimersByTimeAsync(29_999));
  expect(screen.getAllByText("Submitting cancellation…")).toHaveLength(2);
  await act(async () => post.resolve(new Response(new ReadableStream(), { status: 200 })));
  expect(screen.getAllByText(/Cancellation request accepted/)).toHaveLength(2);
  await act(async () => { fireEvent.click(screen.getByText("Historical output")); });
  expect(screen.getByText("Retained note")).toBeVisible();
  await act(async () => vi.advanceTimersByTimeAsync(29_000));
  await act(async () => firstPage.resolve(Response.json([])));
  expect(lists).toBe(3);
  await act(async () => vi.advanceTimersByTimeAsync(999));
  expect(screen.queryByText(/timed out/)).toBeNull();
  expect(screen.queryByText("Check task state")).toBeNull();
  await act(async () => vi.advanceTimersByTimeAsync(1));
  expect(screen.getByText(/State refresh failed:.*timed out/)).toBeVisible();
  expect(screen.getAllByText("Current task state is unconfirmed.")).toHaveLength(2);
  expect(screen.getAllByText(/Cancellation request accepted/)).toHaveLength(2);
  expect(cancel).toBeDisabled();
  fireEvent.click(screen.getByText("Check task state"));
  expect(lists).toBe(4);
  await act(async () => {
    if (late === "failure") headers.reject(new Error("late failure"));
    else body.resolve([{ ...card, state_version: 99, status: "failed" }]);
  });
  expect(cancel).toBeDisabled();
  await act(async () => recovery.resolve(Response.json([card])));
  expect(cancel).toBeEnabled();
  expect(screen.queryByText(/State refresh failed/)).toBeNull();
  expect([posts, lists]).toEqual([1, 4]);
});

it.each([1, 3])("keeps a new readmission's GET at version %i independent of an earlier scope's late 200", async (version) => {
  const first = deferred<Response>();
  const confirmation = deferred<Response>();
  const card = wikiJob({ status: "completed_with_attention" });
  const posts: { paths: string[]; operation_id: string }[] = [];
  let lists = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      posts.push(JSON.parse(String(init.body)));
      return posts.length === 1 ? first.promise : Response.json({});
    }
    if (url.includes("/details")) return Response.json({ ...card, state_version: 3, attempts: [1], current_attempt: 1,
      items: [], outputs: [], next_offset: null, actions: { readmit: true } });
    if (++lists === 1) return Response.json([card]);
    if (lists === 2) return confirmation.promise;
    return Response.json([{ ...card, state_version: version }]);
  }));
  render(<MountedChat />);
  fireEvent.click(await screen.findByText("Task details"));
  const button = await screen.findByText("Re-admit selected scope");
  const submit = (path: string) => {
    fireEvent.change(screen.getByLabelText("Existing note paths"), { target: { value: path } });
    fireEvent.click(button);
  };
  vi.useFakeTimers();
  submit("A.md");
  await act(async () => vi.advanceTimersByTimeAsync(30_000));
  await act(async () => submit("B.md"));
  expect(posts.map((post) => post.paths)).toEqual([["A.md"], ["B.md"]]);
  expect(posts[0].operation_id).not.toBe(posts[1].operation_id);
  expect(lists).toBe(2);
  await act(async () => first.resolve(Response.json({})));
  await act(async () => confirmation.resolve(Response.json([{ ...card, state_version: version }])));
  expect(screen.getAllByText(/Scope readmission request accepted/)).toHaveLength(2);
  if (version === 3) {
    expect(button).toBeEnabled();
    expect(lists).toBe(2);
    await act(async () => submit("A.md"));
    expect(posts[2].operation_id).not.toBe(posts[0].operation_id);
  } else {
    expect(button).toBeDisabled();
    expect(screen.getByText(/Could not confirm/)).toBeVisible();
  }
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

it("checks a retried continuation in its own session after its dialog closes", async () => {
  const post = deferred<Response>();
  const card = wikiJob({ status: "cancelled", settlement_phase: "confirmed" });
  const ids: string[] = [];
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      ids.push(JSON.parse(String(init.body)).operation_id);
      if (ids.length === 1) throw new TypeError("disconnected");
      return post.promise;
    }
    if (url.includes("/details")) return Response.json({ ...card, attempts: [1], current_attempt: 1,
      items: [], outputs: [], next_offset: null, actions: { retry: true } });
    reads.push(new URL(url).pathname);
    return Response.json([card]);
  }));
  const view = render(<WikiJobCards sessionId="original" />);
  const open = async () => {
    fireEvent.click(await screen.findByText("Task details"));
    return screen.findByText("Continue unfinished work");
  };
  fireEvent.click(await open());
  expect(await screen.findAllByText(/Acceptance is unconfirmed/)).toHaveLength(2);
  await act(async () => {
    useSessionStore.setState({ activeSessionId: "other" });
    view.rerender(<WikiJobCards sessionId="other" />);
  });
  const retry = await open();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(ids).toHaveLength(1);
  fireEvent.click(retry);
  fireEvent.click(screen.getByText("Close details"));
  expect(screen.getByText("Submitting continuation…")).toBeVisible();
  await act(async () => post.resolve(Response.json({})));
  expect(screen.getByText("Continuation request accepted for attempt 1.")).toBeVisible();
  expect(ids).toEqual([expect.any(String), ids[0]]);
  expect(reads).toEqual(["/api/sessions/original/wiki-jobs", "/api/sessions/other/wiki-jobs", "/api/sessions/other/wiki-jobs"]);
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
  expect(await screen.findAllByText(/Verification request accepted/)).toHaveLength(2);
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
  expect(screen.getByRole("status")).toHaveTextContent("Submitting cancellation…");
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

it.each(["before", "after"])("shares a stalled verification when its 200 arrives %s the explicit retry disconnects", async (timing) => {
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
  fireEvent.click(await screen.findByText("Task details"));
  const verify = await screen.findByText(label);
  vi.useFakeTimers();
  fireEvent.click(verify);
  expect(screen.getAllByText("Submitting verification…")).toHaveLength(2);
  fireEvent.click(screen.getByText("Close details"));
  expect(screen.getByText("Submitting verification…")).toBeVisible();
  await act(async () => { fireEvent.click(screen.getByText("Task details")); });
  await act(async () => vi.advanceTimersByTimeAsync(29_999));
  expect(screen.getByText(label)).toBeDisabled();
  fireEvent.click(screen.getByText(label));
  expect(ids).toHaveLength(1);
  await act(async () => vi.advanceTimersByTimeAsync(1));
  expect(screen.getAllByText(/acceptance is unconfirmed/i)).toHaveLength(2);
  expect(screen.getByText(label)).toBeEnabled();
  const checks = screen.getAllByText("Check task state");
  expect(checks).toHaveLength(2);
  const baseline = reads;
  await act(async () => { fireEvent.click(checks[0]); });
  expect(reads).toBe(baseline + 1);
  expect(ids).toHaveLength(1);
  fireEvent.click(screen.getByText(label));
  expect(ids).toEqual([expect.any(String), ids[0]]);
  const before = reads;
  const disconnect = () => act(async () => retry.reject(new TypeError("lost response")));
  if (timing === "after") await disconnect();
  await act(async () => original.resolve(Response.json({ id: card.job_id, attempt: 2 })));
  if (timing === "before") await disconnect();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getAllByText("Verification request accepted for attempt 1.")).toHaveLength(2);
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
  expect(await screen.findAllByText("Verification request accepted for attempt 1.")).toHaveLength(2);
  expect(controls).toHaveLength(2);
  expect(controls[0].operation_id).toEqual(expect.any(String));
  if (status === 200) expect(controls[1].operation_id).not.toBe(controls[0].operation_id);
  else expect(controls[1]).toEqual(controls[0]);
});
