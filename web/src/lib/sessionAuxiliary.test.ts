import { deferred } from "../test-support/deferred";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { loadBgTaskSnapshot, observeSessionAuxiliary } from "./hydrateSession";
import { handleWsMessage } from "../hooks/useWebSocket";
import { useSessionStore, type BgTask } from "../stores/sessionStore";

const bg = { id: "task", session_id: "s", status: "running", command: "echo", description: null,
  started_at: "start", completed_at: null, output_preview: "", has_output: false, preview_truncated: false } satisfies BgTask;
beforeEach(() => {
  useSessionStore.setState(useSessionStore.getInitialState(), true);
  useSessionStore.setState({ token: "token", dispatchGeneration: "service", bgTasks: { s: [bg] } });
});
afterEach(() => vi.unstubAllGlobals());

it("accepts completion across two background snapshots sharing a running baseline", async () => {
  const a = deferred<Response>(), b = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn().mockImplementationOnce(() => a.promise).mockImplementationOnce(() => b.promise));
  const first = loadBgTaskSnapshot("s"), second = loadBgTaskSnapshot("s");
  a.resolve(Response.json([{ ...bg }]));
  await first;
  b.resolve(Response.json([{ ...bg, status: "completed" }]));
  await second;
  expect(useSessionStore.getState().bgTasks.s[0].status).toBe("completed");
});

it("keeps a completed background task when a later-started running snapshot arrives last", async () => {
  const a = deferred<Response>(), b = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn().mockImplementationOnce(() => a.promise).mockImplementationOnce(() => b.promise));
  const first = loadBgTaskSnapshot("s"), second = loadBgTaskSnapshot("s");
  a.resolve(Response.json([{ ...bg, status: "completed" }]));
  await first;
  b.resolve(Response.json([{ ...bg }]));
  await second;
  expect(useSessionStore.getState().bgTasks.s[0].status).toBe("completed");
});

it("accepts an older-started completed background task response after the newer running response", async () => {
  const a = deferred<Response>(), b = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn().mockImplementationOnce(() => a.promise).mockImplementationOnce(() => b.promise));
  const first = loadBgTaskSnapshot("s"), second = loadBgTaskSnapshot("s");
  b.resolve(Response.json([{ ...bg }]));
  await second;
  a.resolve(Response.json([{ ...bg, status: "completed" }]));
  await first;
  expect(useSessionStore.getState().bgTasks.s[0].status).toBe("completed");
});

it("keeps real BG completion and a new task while both old lists finish", async () => {
  const a = deferred<Response>(), b = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn().mockImplementationOnce(() => a.promise).mockImplementationOnce(() => b.promise));
  const first = loadBgTaskSnapshot("s"), second = loadBgTaskSnapshot("s");
  handleWsMessage({ type: "bg_completed", session_id: "s", task_id: "task", status: "completed", exit_code: 0, completed_at: "now" });
  handleWsMessage({ type: "bg_started", session_id: "s", task_id: "new", command: "pwd", started_at: "now" });
  b.resolve(Response.json([bg])); await second;
  a.resolve(Response.json([bg])); await first;
  expect(useSessionStore.getState().bgTasks.s).toEqual([
    expect.objectContaining({ id: "task", status: "completed" }), expect.objectContaining({ id: "new", status: "running" }),
  ]);
});

it.each(["unknown", null] as const)("allows an old list's terminal fact without replacing newer detail delivery (%s)", async (disposition) => {
  const a = deferred<Response>(), b = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn().mockImplementationOnce(() => a.promise).mockImplementationOnce(() => b.promise));
  const list = loadBgTaskSnapshot("s");
  const detail = observeSessionAuxiliary("s", "task");
  b.resolve(Response.json({ ...bg, delivery_disposition: disposition,
    delivery_error: disposition ? "New delivery" : null }));
  await detail.done;
  a.resolve(Response.json([{ ...bg, status: "completed", output_preview: "Terminal preview", has_output: true,
    delivery_disposition: "stopped", delivery_error: "Old delivery" }]));
  await list;
  expect(useSessionStore.getState().bgTasks.s[0]).toMatchObject({
    status: "completed", output_preview: "Terminal preview",
    delivery_disposition: disposition, delivery_error: disposition ? "New delivery" : null,
  });
});

it("cancels only the background observation", async () => {
  const response = deferred<Response>();
  const fetcher = vi.fn((_url: RequestInfo | URL) => response.promise);
  vi.stubGlobal("fetch", fetcher);
  const read = observeSessionAuxiliary("s");
  read.cancel();
  response.resolve(Response.json([{ ...bg, status: "completed" }]));
  await read.done;
  expect(useSessionStore.getState().bgTasks.s[0].status).toBe("running");
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(String(fetcher.mock.calls[0][0])).not.toContain("cancel");
});
