import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { loadIdentity } from "./loadIdentity";
import { useSessionStore } from "../stores/sessionStore";
import { deferred } from "../test-support/deferred";

beforeEach(() => {
  useSessionStore.setState(useSessionStore.getInitialState(), true);
  useSessionStore.setState({ token: "tok-1", accountGeneration: 1, dispatchGeneration: "gen-1" });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

it("deduplicates concurrent identity reads for the exact same account, token and service generation", async () => {
  const reply = deferred<Response>();
  const fetcher = vi.fn(() => reply.promise);
  vi.stubGlobal("fetch", fetcher);

  const first = loadIdentity();
  const second = loadIdentity();
  expect(fetcher).toHaveBeenCalledTimes(1);

  reply.resolve(Response.json({ user_id: "u1", label: "alice", is_admin: true }));
  await Promise.all([first, second]);
  expect(useSessionStore.getState().identity?.label).toBe("alice");
});

it("starts a fresh read when service generation changes and drops stale responses", async () => {
  const firstReply = deferred<Response>();
  const secondReply = deferred<Response>();
  const fetcher = vi.fn()
    .mockReturnValueOnce(firstReply.promise)
    .mockReturnValueOnce(secondReply.promise);
  vi.stubGlobal("fetch", fetcher);

  const stale = loadIdentity();
  useSessionStore.setState({ dispatchGeneration: "gen-2" });
  const fresh = loadIdentity();
  expect(fetcher).toHaveBeenCalledTimes(2);

  secondReply.resolve(Response.json({ user_id: "u1", label: "fresh-user", is_admin: true }));
  await fresh;
  expect(useSessionStore.getState().identity?.label).toBe("fresh-user");

  // A late 401 or stale 200 from gen-1 must not overwrite gen-2 state.
  firstReply.resolve(new Response(null, { status: 401 }));
  await stale;
  expect(useSessionStore.getState().token).toBe("tok-1");
  expect(useSessionStore.getState().identity?.label).toBe("fresh-user");
});

it("allows an initial null-to-generation establishment without dropping the sole read, while separating later restarts", async () => {
  useSessionStore.setState({ dispatchGeneration: null });
  const initialReply = deferred<Response>();
  const restartReply = deferred<Response>();
  const fetcher = vi.fn()
    .mockReturnValueOnce(initialReply.promise)
    .mockReturnValueOnce(restartReply.promise);
  vi.stubGlobal("fetch", fetcher);

  const initial = loadIdentity();
  // Service establishes its first generation while initial read is in flight.
  useSessionStore.setState({ dispatchGeneration: "gen-1" });
  initialReply.resolve(Response.json({ user_id: "u1", label: "initial-user", is_admin: false }));
  await initial;
  expect(useSessionStore.getState().identity?.label).toBe("initial-user");

  // Later service restart starts a new read and blocks stale responses.
  const stale = loadIdentity();
  useSessionStore.setState({ dispatchGeneration: "gen-2" });
  restartReply.resolve(Response.json({ user_id: "u1", label: "stale-should-drop", is_admin: false }));
  await stale;
  expect(useSessionStore.getState().identity?.label).toBe("initial-user");
});
