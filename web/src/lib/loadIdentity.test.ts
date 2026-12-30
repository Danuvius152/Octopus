import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { loadIdentity } from "./loadIdentity";
import { handleWsMessage } from "../hooks/useWebSocket";
import { commitBrowserLogin, useSessionStore, type Identity } from "../stores/sessionStore";
import { deferred } from "../test-support/deferred";

vi.unmock("./browserLoginWrite");

// Keep the real login writer. jsdom lacks IndexedDB, so supply just its two
// asynchronous success events for an existing database.
function loginDatabase(hold?: "open" | "transaction") {
  const waiting = deferred<void>();
  const release = deferred<void>();
  function request(phase: "open" | "transaction", result?: unknown) {
    const req = { result, onsuccess: () => {} };
    if (phase === hold) waiting.resolve();
    void (phase === hold ? release.promise : Promise.resolve()).then(() => req.onsuccess());
    return req;
  }
  vi.stubGlobal("indexedDB", {
    open: () => request("open", {
      transaction: () => ({ objectStore: () => ({ get: () => request("transaction") }) }),
      close: () => {},
    }),
  });
  return { waiting: waiting.promise, release: release.resolve };
}

beforeEach(async () => {
  loginDatabase();
  useSessionStore.setState(useSessionStore.getInitialState(), true);
  await commitBrowserLogin("tok-1");
});

afterEach(() => {
  localStorage.removeItem("octopus_token");
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function acceptDispatchGeneration(generation: string) {
  handleWsMessage({
    type: "dispatch_state",
    session_id: "identity-session",
    dispatch_state: { generation, revision: 1, paused: false, active_request_id: null, active_operation: null, items: [] },
  });
  expect(useSessionStore.getState().dispatchGeneration).toBe(generation);
}

const memberIdentity: Identity = { user_id: "u1", label: "member", is_admin: false };
const adminIdentity: Identity = { user_id: "u1", label: "old-admin", is_admin: true };

function pendingIdentityBody() {
  const bodyStarted = deferred<void>();
  const body = deferred<Identity>();
  const response = new Response();
  vi.spyOn(response, "json").mockImplementation(() => {
    bodyStarted.resolve();
    return body.promise;
  });
  return { response, started: bodyStarted.promise, resolve: body.resolve };
}

it.each([
  { start: "gen-1", next: "gen-2", scope: "a retired service" },
  { start: null, next: "gen-1", scope: "before the first snapshot" },
])("keeps the current non-admin identity when the old admin body from $scope finishes later", async ({ start, next }) => {
  if (start) acceptDispatchGeneration(start);
  const oldBody = pendingIdentityBody();
  const fetcher = vi.fn()
    .mockResolvedValueOnce(oldBody.response)
    .mockResolvedValueOnce(Response.json(memberIdentity));
  vi.stubGlobal("fetch", fetcher);

  const stale = loadIdentity();
  await oldBody.started;
  acceptDispatchGeneration(next);
  await loadIdentity();
  expect(useSessionStore.getState().identity).toEqual(memberIdentity);

  oldBody.resolve(adminIdentity);
  await stale;
  expect(useSessionStore.getState().identity).toEqual(memberIdentity);
});

it("drops a parsed identity from a retired generation even without a newer read", async () => {
  acceptDispatchGeneration("gen-1");
  const oldBody = pendingIdentityBody();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(oldBody.response));

  const stale = loadIdentity();
  await oldBody.started;
  acceptDispatchGeneration("gen-2");
  oldBody.resolve(adminIdentity);
  await stale;

  expect(useSessionStore.getState().identity).toBeNull();
});

it("keeps the token when the sole read from an unknown generation gets a 401 after two generations", async () => {
  const reply = deferred<Response>();
  const fetcher = vi.fn(() => reply.promise);
  vi.stubGlobal("fetch", fetcher);

  const stale = loadIdentity();
  acceptDispatchGeneration("gen-1");
  acceptDispatchGeneration("gen-2");
  reply.resolve(new Response(null, { status: 401 }));
  await stale;

  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(useSessionStore.getState().token).toBe("tok-1");
});

it("deduplicates concurrent identity reads for the exact same account, token and service generation", async () => {
  const reply = deferred<Response>();
  const fetcher = vi.fn(() => reply.promise);
  vi.stubGlobal("fetch", fetcher);

  const first = loadIdentity();
  const second = loadIdentity();
  expect(fetcher).toHaveBeenCalledTimes(1);

  reply.resolve(Response.json(memberIdentity));
  await Promise.all([first, second]);
  expect(useSessionStore.getState().identity).toEqual(memberIdentity);
});

it("accepts a successful read already parsing when the first service snapshot arrives", async () => {
  const body = pendingIdentityBody();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(body.response));

  const read = loadIdentity();
  await body.started;
  acceptDispatchGeneration("gen-1");
  body.resolve(memberIdentity);
  await read;
  expect(useSessionStore.getState().identity).toEqual(memberIdentity);
  expect(useSessionStore.getState().token).toBe("tok-1");
});

it("ends the sign-in when the read from before the first snapshot gets a 401 in that scope", async () => {
  useSessionStore.getState().setIdentity(memberIdentity);
  const reply = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(() => reply.promise));

  const read = loadIdentity();
  acceptDispatchGeneration("gen-1");
  reply.resolve(new Response(null, { status: 401 }));
  await read;

  expect(useSessionStore.getState()).toMatchObject({ token: "", identity: null });
  expect(localStorage.getItem("octopus_token")).toBe("");
});

it("keeps the new account on the same token when the previous account's body finishes later", async () => {
  useSessionStore.getState().setIdentity(adminIdentity);
  const body = pendingIdentityBody();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(body.response));

  const stale = loadIdentity();
  await body.started;
  const newIdentity = { ...memberIdentity, user_id: "u2" };
  useSessionStore.getState().setIdentity(newIdentity);
  body.resolve(adminIdentity);
  await stale;

  expect(useSessionStore.getState()).toMatchObject({ token: "tok-1", identity: newIdentity });
});

it.each(["localStorage", "IndexedDB"])("retires the current view on 401 if %s is unavailable", async fault => {
  useSessionStore.getState().setIdentity(memberIdentity);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 401 })));
  const cookie = vi.spyOn(document, "cookie", "set");
  const deny = () => { throw new DOMException("denied", "SecurityError"); };
  const blocked = fault === "localStorage" ? vi.spyOn(Storage.prototype, "getItem").mockImplementation(deny)
    : vi.spyOn(indexedDB, "open").mockImplementation(deny);
  await loadIdentity();
  expect(useSessionStore.getState()).toMatchObject({ token: "", identity: null });
  blocked.mockRestore();
  expect(localStorage.getItem("octopus_token")).toBe("tok-1");
  window.dispatchEvent(new StorageEvent("storage", { storageArea: localStorage, key: "octopus_token" }));
  expect(useSessionStore.getState().token).toBe("");
  localStorage.setItem("octopus_token", "tok-2");
  window.dispatchEvent(new Event("focus"));
  expect(useSessionStore.getState().token).toBe("tok-2");
  expect(cookie).not.toHaveBeenCalled();
});

it("keeps the new token when the previous token's read returns 401", async () => {
  const reply = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(() => reply.promise));
  const stale = loadIdentity();
  await commitBrowserLogin("tok-2");
  reply.resolve(new Response(null, { status: 401 }));
  await stale;

  expect(useSessionStore.getState().token).toBe("tok-2");
});

it.each([
  { outcome: "a network error", fetcher: () => Promise.reject(new TypeError("offline")) },
  { outcome: "a non-401 failure", fetcher: () => Promise.resolve(new Response(null, { status: 503 })) },
])("keeps the current sign-in after $outcome", async ({ fetcher }) => {
  useSessionStore.getState().setIdentity(memberIdentity);
  vi.stubGlobal("fetch", fetcher);

  await loadIdentity();

  expect(useSessionStore.getState()).toMatchObject({ token: "tok-1", identity: memberIdentity });
});

it.each(["open", "transaction"] as const)("includes IndexedDB %s in the original 30s identity deadline", async phase => {
  vi.useFakeTimers();
  const lock = loginDatabase(phase);
  const headers = deferred<Response>();
  const fetcher = vi.fn().mockReturnValueOnce(headers.promise).mockResolvedValueOnce(Response.json(memberIdentity));
  vi.stubGlobal("fetch", fetcher);
  const finished = vi.fn();
  const first = loadIdentity().then(finished);
  await vi.advanceTimersByTimeAsync(29_000);
  headers.resolve(new Response(null, { status: 401 }));
  await lock.waiting;
  await vi.advanceTimersByTimeAsync(999);
  expect(finished).not.toHaveBeenCalled();
  await vi.advanceTimersByTimeAsync(1);
  try {
    expect(finished).toHaveBeenCalledOnce();
  } catch (error) {
    lock.release();
    await first;
    throw error;
  }

  // Release one stale login write without a newer read to protect us.
  if (phase === "transaction") {
    lock.release();
    await vi.advanceTimersByTimeAsync(0);
    expect(localStorage.getItem("octopus_token")).toBe("tok-1");
  }
  await loadIdentity();
  expect(fetcher).toHaveBeenCalledTimes(2);
  expect(useSessionStore.getState()).toMatchObject({ token: "tok-1", identity: memberIdentity });
  if (phase === "open") {
    loginDatabase();
    await commitBrowserLogin("tok-2");
    lock.release();
    await vi.advanceTimersByTimeAsync(0);
    expect(localStorage.getItem("octopus_token")).toBe("tok-2");
    expect(useSessionStore.getState().token).toBe("tok-2");
  }
});

it.each(["new read", "retired generation", "shared login", "new account"] as const)(
  "rechecks a queued 401 after a %s before clearing the browser login", async change => {
    const lock = loginDatabase("transaction");
    vi.stubGlobal("fetch", vi.fn()
      .mockResolvedValueOnce(new Response(null, { status: 401 }))
      .mockResolvedValueOnce(Response.json(memberIdentity)));
    useSessionStore.getState().setIdentity(adminIdentity);
    const read = loadIdentity();
    await lock.waiting;
    acceptDispatchGeneration("gen-1");
    if (change === "new read") await loadIdentity();
    if (change === "retired generation") acceptDispatchGeneration("gen-2");
    if (change === "shared login") localStorage.setItem("octopus_token", "tok-2");
    if (change === "new account") useSessionStore.getState().setIdentity({ ...memberIdentity, user_id: "u2" });
    lock.release();
    await read;
    const token = change === "shared login" ? "tok-2" : "tok-1";
    expect(localStorage.getItem("octopus_token")).toBe(token);
    expect(useSessionStore.getState().token).toBe(token);
  },
);

it("preserves login if reading the shared token consumes the last of the deadline before timers run", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 401 })));
  const lock = loginDatabase("transaction");
  const read = loadIdentity();
  await lock.waiting;
  await vi.advanceTimersByTimeAsync(29_999);
  const get = localStorage.getItem.bind(localStorage);
  vi.spyOn(Storage.prototype, "getItem").mockImplementationOnce(key => {
    vi.setSystemTime(Date.now() + 1);
    return get(key);
  });
  lock.release();
  await read;
  expect(useSessionStore.getState().token).toBe("tok-1");
  expect(localStorage.getItem("octopus_token")).toBe("tok-1");
});

it.each(["headers", "body"] as const)(
  "times out a hung identity %s read after 30s, clears inFlight, and allows a later 401 recheck",
  async (phase) => {
    vi.useFakeTimers();
    useSessionStore.getState().setIdentity(memberIdentity);
    let capturedSignal: AbortSignal | null | undefined;
    const fetcher = vi.fn((_url: RequestInfo | URL, init?: RequestInit) => {
      if (fetcher.mock.calls.length === 1) {
        capturedSignal = init?.signal;
        if (phase === "headers") return new Promise<Response>(() => {});
        const response = new Response(null, { status: 200 });
        vi.spyOn(response, "json").mockReturnValue(new Promise<Identity>(() => {}));
        return Promise.resolve(response);
      }
      return Promise.resolve(new Response(null, { status: 401 }));
    });
    vi.stubGlobal("fetch", fetcher);

    const first = loadIdentity();
    await vi.advanceTimersByTimeAsync(30_000);
    await first;

    expect(capturedSignal?.aborted).toBe(true);
    expect(useSessionStore.getState()).toMatchObject({ token: "tok-1", identity: memberIdentity });

    await loadIdentity();
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(useSessionStore.getState()).toMatchObject({ token: "", identity: null });
  },
);
