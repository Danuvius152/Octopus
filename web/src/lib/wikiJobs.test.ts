import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { waitFor } from "@testing-library/react";
import { controlWikiJob, loadWikiJobDetail, reconcileWikiJobs, refreshWikiJobs, wikiJobsAwaitingConfirmation } from "./wikiJobs";
import { wikiJob } from "./wikiJobs.fixture";
import { useSessionStore } from "../stores/sessionStore";
import { handleWsMessage } from "../hooks/useWebSocket";
import { deferred } from "../test-support/deferred";
import { applySessionSnapshot } from "./hydrateSession";

beforeEach(() => useSessionStore.setState({
  token: "token-a", wikiJobs: {}, wikiJobDirty: {}, wikiJobConfirmations: {}, wikiJobReadErrors: {}, activeSessionId: "original", dispatchGeneration: "service-a",
  dispatchStates: {}, retiredDispatchGenerations: [], messages: {}, lastAppliedSeq: { original: 9 },
}));
afterEach(() => { useSessionStore.setState({ token: "" }); vi.unstubAllGlobals(); });

it("does not classify an old service's 404 as a missing task in the new service", async () => {
  let finish!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => { finish = resolve; })));
  const pending = loadWikiJobDetail(wikiJob(), 1);
  useSessionStore.setState({ dispatchGeneration: "service-b" });
  finish(Response.json({ detail: "Wiki job not found" }, { status: 404 }));
  await expect(pending).rejects.toThrow("Account or service changed");
});

it("never replaces a newer completed version with a delayed running snapshot", () => {
  useSessionStore.getState().mergeWikiJobs("original", [wikiJob({ state_version: 5, status: "completed" })]);
  useSessionStore.getState().mergeWikiJobs("original", [wikiJob({ state_version: 4, status: "running" })]);
  expect(useSessionStore.getState().wikiJobs.original[0].status).toBe("completed");
  expect(useSessionStore.getState().wikiJobs.original).toHaveLength(1);
});

it("updates current availability independently of version while retaining the newest saved facts", () => {
  const store = useSessionStore.getState();
  const saved = wikiJob({ state_version: 5, current_state: "available", current_index_pending: 0,
    effects: { recorded: 2, applied: 2, index_pending: 1 } });
  store.mergeWikiJobs("original", [saved]);
  store.mergeWikiJobs("original", [wikiJob({ state_version: 3, status: "queued", current_state: "unavailable" })]);
  expect(useSessionStore.getState().wikiJobs.original[0])
    .toMatchObject({ state_version: 5, status: "running", current_state: "unavailable", current_index_pending: null });
  store.mergeWikiJobs("original", [saved]);
  expect(useSessionStore.getState().wikiJobs.original[0]).toEqual(saved);
});

it.each(["account", "service", "initial-null-generation"])("rejects a late response after %s changes", async (change) => {
  if (change === "initial-null-generation") useSessionStore.setState({ dispatchGeneration: null });
  let finish!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => { finish = resolve; })));
  const fetching = refreshWikiJobs("original");
  if (change === "account") useSessionStore.getState().setToken("another-account");
  else useSessionStore.setState({ dispatchGeneration: "service-b" });
  finish(new Response(JSON.stringify([wikiJob({ state_version: 99 })])));
  await fetching;
  expect(useSessionStore.getState().wikiJobs.original).toBeUndefined();
});

it("coalesces notifications but refetches an invalidation received during the request", async () => {
  let finish!: (response: Response) => void;
  const fetcher = vi.fn().mockImplementationOnce(() => new Promise<Response>((resolve) => { finish = resolve; }))
    .mockResolvedValueOnce(new Response(JSON.stringify([wikiJob({ state_version: 2, status: "completed" })])));
  vi.stubGlobal("fetch", fetcher);
  const first = refreshWikiJobs("original");
  const following = refreshWikiJobs("original");
  const last = refreshWikiJobs("original");
  finish(new Response(JSON.stringify([wikiJob()])));
  await Promise.all([first, following, last]);
  expect(fetcher).toHaveBeenCalledTimes(2);
  expect(useSessionStore.getState().wikiJobs.original[0].state_version).toBe(2);
});

it("refreshes from a notice without appending a model turn or moving the transcript watermark", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify([wikiJob()]))));
  handleWsMessage({ type: "wiki_job_changed", session_id: "original", vault_id: "vault-1", job_id: "job-1", state_version: 1 });
  await waitFor(() => expect(useSessionStore.getState().wikiJobs.original).toHaveLength(1));
  expect(useSessionStore.getState().messages.original).toBeUndefined();
  expect(useSessionStore.getState().lastAppliedSeq.original).toBe(9);
});

it("sends the displayed attempt and vault once, then reports a stale control", async () => {
  const fetcher = vi.fn(async (url: string) => String(url).includes("/cancel")
    ? new Response("{}", { status: 409 })
    : new Response(JSON.stringify([wikiJob({ state_version: 3, attempt: 2 })])));
  vi.stubGlobal("fetch", fetcher);
  await expect(controlWikiJob("original", wikiJob(), "cancel")).rejects.toThrow("task changed");
  await refreshWikiJobs("original");
  const post = fetcher.mock.calls.find(([url]) => String(url).includes("/cancel"));
  expect(JSON.parse((post as unknown as [string, RequestInit])[1].body as string)).toEqual({
    expected_attempt: 1, expected_vault_id: "vault-1", operation_id: expect.stringMatching(/^[a-f\d-]{36}$/),
  });
  expect(fetcher.mock.calls.filter(([url]) => String(url).includes("/cancel"))).toHaveLength(1);
  expect(useSessionStore.getState().wikiJobs.original[0].attempt).toBe(2);
});

it("retires an archived control when its context proves a service change before dispatch", async () => {
  useSessionStore.setState({ dispatchGeneration: null, contextStates: {} });
  const archive = { archived: true, messages: [], context_generation: "G", context_state: null };
  applySessionSnapshot("original", archive);
  const response = deferred<Response>();
  const fetcher = vi.fn().mockReturnValueOnce(response.promise).mockResolvedValue(Response.json([]));
  vi.stubGlobal("fetch", fetcher);
  const original = controlWikiJob("original", wikiJob(), "cancel");
  applySessionSnapshot("original", { ...archive, context_generation: "H" });
  expect(useSessionStore.getState().dispatchGeneration).toBeNull();
  response.resolve(Response.json({}));
  expect(await original).toEqual({ state: "obsolete" });
  expect(fetcher).toHaveBeenCalledTimes(1);
});

it.each(["G", "H"])("matches an archived verification to the first dispatch generation %s", async (generation) => {
  useSessionStore.setState({ dispatchGeneration: null, contextStates: {} });
  const archive = { archived: true, messages: [], context_generation: "G", context_state: null };
  applySessionSnapshot("original", archive);
  expect(useSessionStore.getState().contextStates.original.generation).toBe("G");
  expect(useSessionStore.getState().dispatchGeneration).toBeNull();
  const card = wikiJob({ status: "cancelled", settlement_phase: "confirmed" });
  const ids: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method !== "POST") return Response.json([card]);
    ids.push(JSON.parse(String(init.body)).operation_id);
    if (ids.length === 1) throw new TypeError("lost response");
    return Response.json({ id: card.job_id, attempt: card.attempt });
  }));
  const verify = () => controlWikiJob("original", card, "verify");
  await expect(verify()).rejects.toThrow("lost response");
  useSessionStore.setState({ activeSessionId: "live" });
  applySessionSnapshot("live", { messages: [], active_attempt: null, dispatch_state: {
    generation, revision: 1, paused: false, active_request_id: null, active_operation: null, items: [],
  } });
  expect(useSessionStore.getState().dispatchGeneration).toBe(generation);
  useSessionStore.setState({ activeSessionId: "original" });
  applySessionSnapshot("original", { ...archive, context_generation: generation });
  expect(ids).toHaveLength(1);
  const result = await verify();
  if (result.state !== "accepted") throw new Error("Expected a verification receipt");
  await result.refresh;
  expect(ids).toEqual([expect.any(String), expect.any(String)]);
  if (generation === "G") expect(ids[1]).toBe(ids[0]);
  else expect(ids[1]).not.toBe(ids[0]);
});

it.each([
  { dispatchGeneration: "service-b" }, { accountGeneration: 999 }, { token: "token-b" }, { activeSessionId: "another" },
])("isolates late cancellation receipts after leaving and returning via %j", async (away) => {
  const original = deferred<Response>();
  const ids: string[] = [];
  let reads = 0;
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method !== "POST") { reads++; return Response.json([wikiJob()]); }
    ids.push(JSON.parse(String(init.body)).operation_id);
    if (ids.length === 1) return original.promise;
    if (ids.length === 3) throw new TypeError("unconfirmed");
    return Response.json({});
  }));
  const cancel = () => controlWikiJob("original", wikiJob(), "cancel");
  const first = cancel();
  const { accountGeneration } = useSessionStore.getState();
  useSessionStore.setState(away);
  useSessionStore.setState({ dispatchGeneration: "service-a", token: "token-a", accountGeneration, activeSessionId: "original" });
  const confirmed = await cancel();
  if (confirmed.state !== "accepted") throw new Error("Expected a cancellation receipt");
  await confirmed.refresh;
  if ("activeSessionId" in away) expect(ids[1]).toBe(ids[0]);
  else expect(ids[1]).not.toBe(ids[0]);
  await expect(cancel()).rejects.toThrow("unconfirmed");
  expect(ids[2]).not.toBe(ids[1]);
  const before = reads;
  original.resolve(Response.json({}));
  expect(await first).toEqual({ state: "obsolete" });
  expect(reads).toBe(before);
  expect(wikiJobsAwaitingConfirmation(useSessionStore.getState(), "original")).toBe(false);
  useSessionStore.setState({ connected: false });
  useSessionStore.setState({ connected: true });
  expect(ids).toHaveLength(3);
  const retried = await cancel();
  expect(ids[3]).toBe(ids[2]);
  if (retried.state === "accepted") await retried.refresh;
});

it("matches unconfirmed controls by vault, job, action and the submitted readmission scope", async () => {
  const ids: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method !== "POST") return Response.json([]);
    ids.push(JSON.parse(String(init.body)).operation_id);
    return Response.json({}, { status: 503 });
  }));
  const scope = { paths: ["A.md"], creation: { purpose: "requested_knowledge_page" as const, paths: ["New.md"] } };
  const send = async (...args: Parameters<typeof controlWikiJob>) => {
    await expect(controlWikiJob(...args)).rejects.toThrow("503");
  };
  await send("original", wikiJob(), "readmit", scope);
  await send("original", wikiJob({ vault_id: "other" }), "readmit", scope);
  await send("original", wikiJob({ job_id: "other" }), "readmit", scope);
  await send("original", wikiJob(), "readmit", { ...scope, paths: ["B.md"] });
  await send("original", wikiJob(), "readmit", { ...scope, creation: { ...scope.creation, paths: ["Other.md"] } });
  await send("original", wikiJob(), "retry");
  await send("original", wikiJob(), "verify");
  expect(new Set(ids).size).toBe(7);
  await send("original", wikiJob({ state_version: 2 }), "readmit", scope);
  expect(ids[7]).toBe(ids[0]);
});

it("clears another account's cached cards and rejects malformed card data", async () => {
  useSessionStore.getState().mergeWikiJobs("original", [wikiJob()]);
  useSessionStore.getState().setToken("token-b");
  expect(useSessionStore.getState().wikiJobs).toEqual({});
  expect(useSessionStore.getState().wikiJobDirty).toEqual({});
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify([{ job_id: "broken" }]))));
  await expect(refreshWikiJobs("original")).rejects.toThrow("invalid state snapshot");
  expect(useSessionStore.getState().wikiJobs).toEqual({});
});

it("recovers the exact old-vault card after a failed terminal refresh and session switch", async () => {
  useSessionStore.getState().mergeWikiJobs("original", [wikiJob()]);
  const fetcher = vi.fn().mockResolvedValueOnce(new Response("unavailable", { status: 503 }))
    .mockImplementation(async (url: string) => new Response(JSON.stringify(
      String(url).includes("job_id=job-1") && String(url).includes("vault_id=vault-1")
        ? [wikiJob({ status: "completed", state_version: 3 })] : [],
    )));
  vi.stubGlobal("fetch", fetcher);
  handleWsMessage({ type: "wiki_job_changed", session_id: "original", vault_id: "vault-1", job_id: "job-1", state_version: 3 });
  await expect(refreshWikiJobs("original")).rejects.toThrow("503");
  expect(useSessionStore.getState().wikiJobs.original[0].status).toBe("running");
  useSessionStore.setState({ activeSessionId: "another" });
  useSessionStore.setState({ activeSessionId: "original" });
  await refreshWikiJobs("original");
  expect(useSessionStore.getState().wikiJobs.original[0].status).toBe("completed");
  expect(fetcher.mock.calls.some(([url]) => String(url).includes("job_id=job-1") && String(url).includes("vault_id=vault-1"))).toBe(true);
});

it("retains an inactive session's invalidation until that session is opened", async () => {
  useSessionStore.setState({ activeSessionId: "another" });
  const fetcher = vi.fn(async (url: string) => Response.json(String(url).includes("job_id=job-1")
    ? [wikiJob({ status: "completed", state_version: 3 })] : []));
  vi.stubGlobal("fetch", fetcher);
  handleWsMessage({ type: "wiki_job_changed", session_id: "original", vault_id: "vault-1", job_id: "job-1", state_version: 3 });
  expect(fetcher).not.toHaveBeenCalled();
  useSessionStore.setState({ activeSessionId: "original" });
  await refreshWikiJobs("original");
  expect(useSessionStore.getState().wikiJobs.original[0].status).toBe("completed");
});

it("keeps a newer invalidation received while its exact GET is in flight", async () => {
  let finishExact!: (response: Response) => void;
  let requested = false;
  vi.stubGlobal("fetch", vi.fn((url: string) => {
    if (!String(url).includes("job_id=")) return Promise.resolve(Response.json([]));
    if (!requested) {
      requested = true;
      return new Promise<Response>((resolve) => { finishExact = resolve; });
    }
    return Promise.resolve(Response.json([wikiJob({ status: "completed", state_version: 4 })]));
  }));
  handleWsMessage({ type: "wiki_job_changed", session_id: "original", vault_id: "vault-1", job_id: "job-1", state_version: 3 });
  await waitFor(() => expect(finishExact).toBeTypeOf("function"));
  handleWsMessage({ type: "wiki_job_changed", session_id: "original", vault_id: "vault-1", job_id: "job-1", state_version: 4 });
  const pending = refreshWikiJobs("original");
  finishExact(Response.json([wikiJob({ status: "running", state_version: 3 })]));
  await pending;
  expect(useSessionStore.getState().wikiJobs.original[0].state_version).toBe(4);
  expect(useSessionStore.getState().wikiJobs.original[0].status).toBe("completed");
});

it("does not let a different service confirm an accepted task or repeat it from a stale handler", async () => {
  const card = wikiJob();
  useSessionStore.getState().mergeWikiJobs("original", [card]);
  let posts = 0;
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) => {
    if (init?.method === "POST") { posts++; return Response.json({}); }
    return useSessionStore.getState().dispatchGeneration === "service-a"
      ? Response.json({}, { status: 503 }) : Response.json([card]);
  }));
  const cancel = () => controlWikiJob("original", card, "cancel");
  const result = await cancel();
  if (result.state !== "accepted") throw new Error("Expected cancellation receipt");
  expect(await result.refresh).toBe(false);
  useSessionStore.setState({ dispatchGeneration: "service-b" });
  await refreshWikiJobs("original");
  expect(wikiJobsAwaitingConfirmation(useSessionStore.getState(), "original")).toBe(false);
  useSessionStore.setState({ dispatchGeneration: "service-a" });
  expect(wikiJobsAwaitingConfirmation(useSessionStore.getState(), "original")).toBe(true);
  await expect(cancel()).rejects.toThrow(/refresh/i);
  expect(posts).toBe(1);
});

it("recovers a failed control refresh using GET without repeating the POST", async () => {
  useSessionStore.getState().mergeWikiJobs("original", [wikiJob()]);
  let failed = false;
  const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") return Response.json({});
    if (!failed) { failed = true; return new Response("unavailable", { status: 503 }); }
    return Response.json(String(url).includes("job_id=job-1")
      ? [wikiJob({ status: "cancelled", state_version: 2, settlement_phase: "confirmed" })] : []);
  });
  vi.stubGlobal("fetch", fetcher);
  const result = await controlWikiJob("original", wikiJob(), "cancel");
  expect(result.state).toBe("accepted");
  if (result.state !== "accepted") throw new Error("Expected original POST receipt");
  expect(await result.refresh).toBe(false);
  expect(useSessionStore.getState().wikiJobReadErrors.original).toContain("503");
  expect(useSessionStore.getState().wikiJobs.original[0].status).toBe("running");
  await refreshWikiJobs("original");
  expect(useSessionStore.getState().wikiJobs.original[0].status).toBe("cancelled");
  expect(useSessionStore.getState().wikiJobReadErrors.original).toBeUndefined();
  expect(fetcher.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
});

it("refreshes a cached card beyond the first page after missing its terminal notice offline", async () => {
  const old = wikiJob({ vault_id: "historical-vault", job_id: "old-job" });
  useSessionStore.getState().mergeWikiJobs("original", [old]);
  useSessionStore.setState({ connected: false });
  const firstPage = Array.from({ length: 30 }, (_, index) => wikiJob({ job_id: `newer-${index}`, status: "completed" }));
  const fetcher = vi.fn(async (url: string) => Response.json(String(url).includes("job_id=old-job")
    && String(url).includes("vault_id=historical-vault") ? [{ ...old, status: "completed", state_version: 3 }] : firstPage));
  vi.stubGlobal("fetch", fetcher);
  useSessionStore.setState({ connected: true });
  await reconcileWikiJobs("original");
  expect(useSessionStore.getState().wikiJobs.original.find((card) => card.job_id === old.job_id)?.status).toBe("completed");
  expect(fetcher.mock.calls.some(([url]) => String(url).includes("job_id=old-job") && String(url).includes("vault_id=historical-vault"))).toBe(true);
});

it("rechecks completed cards beyond the first page for a retry owned by another entry", async () => {
  const old = wikiJob({ job_id: "old-completed", status: "completed", attempt: 1, state_version: 3 });
  useSessionStore.getState().mergeWikiJobs("original", [old]);
  const firstPage = Array.from({ length: 30 }, (_, index) => wikiJob({ job_id: `new-${index}`, status: "completed" }));
  const fetcher = vi.fn(async (url: string) => Response.json(String(url).includes("job_id=old-completed")
    ? [{ ...old, state_version: 6, attempt: 2, status: "running" }] : firstPage));
  vi.stubGlobal("fetch", fetcher);
  await reconcileWikiJobs("original");
  expect(useSessionStore.getState().wikiJobs.original.find((card) => card.job_id === old.job_id))
    .toMatchObject({ attempt: 2, state_version: 6, status: "running" });
});

it("drops a deleted session from shared Wiki confirmations and ignores its late reads while preserving another session", async () => {
  const card = wikiJob({ state_version: 2, attempt: 1, current_state: "available" });
  const key = JSON.stringify(["service-a", card.vault_id, card.job_id]);
  const delayedA = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (String(url).includes("/sessions/original/")) return delayedA.promise;
    return Response.json([{ ...card, state_version: 3, status: "completed" }]);
  }));
  useSessionStore.getState().acceptWikiJob(card, "service-a", 1);
  useSessionStore.getState().mergeWikiJobs("original", [card], {
    generation: "service-a", confirmations: useSessionStore.getState().wikiJobConfirmations,
  });
  useSessionStore.getState().invalidateWikiJob("other", { vault_id: card.vault_id, job_id: card.job_id, state_version: 3 });
  expect(useSessionStore.getState().wikiJobConfirmations[key].confirmedBy.has("original")).toBe(true);

  const pendingA = refreshWikiJobs("original");
  handleWsMessage({ type: "session_deleted", session_id: "original" });
  delayedA.resolve(Response.json([card]));
  await pendingA.catch(() => {});
  handleWsMessage({ type: "wiki_job_changed", session_id: "original", vault_id: card.vault_id, job_id: card.job_id, state_version: 9 });

  const state = useSessionStore.getState();
  expect(state.wikiJobs.original).toBeUndefined();
  expect(state.wikiJobDirty.original).toBeUndefined();
  expect(state.wikiJobReadErrors.original).toBeUndefined();
  expect(state.wikiJobConfirmations[key]).toBeDefined();
  expect(state.wikiJobConfirmations[key].confirmedBy.has("original")).toBe(false);
  expect(state.wikiJobDirty.other).toBeDefined();

  // Switch to the surviving session B and confirm its refresh and confirmation still work.
  useSessionStore.setState({ activeSessionId: "other" });
  await refreshWikiJobs("other");
  expect(useSessionStore.getState().wikiJobs.other[0]).toMatchObject({ state_version: 3, status: "completed" });
  expect(useSessionStore.getState().wikiJobConfirmations[key].confirmedBy.has("other")).toBe(true);
});
