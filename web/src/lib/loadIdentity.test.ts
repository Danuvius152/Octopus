import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { loadIdentity } from "./loadIdentity";
import { handleWsMessage } from "../hooks/useWebSocket";
import { useSessionStore, type Identity } from "../stores/sessionStore";
import { deferred } from "../test-support/deferred";

beforeEach(() => {
  useSessionStore.setState(useSessionStore.getInitialState(), true);
  useSessionStore.getState().setToken("tok-1");
});

afterEach(() => {
  localStorage.removeItem("octopus_token");
  vi.useRealTimers();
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

it("keeps the new token when the previous token's read returns 401", async () => {
  const reply = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(() => reply.promise));
  const stale = loadIdentity();
  useSessionStore.getState().setToken("tok-2");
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
