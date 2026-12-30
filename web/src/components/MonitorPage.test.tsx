import { deferred } from "../test-support/deferred";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { components } from "../api/contracts";
import { useSessionStore } from "../stores/sessionStore";
import { MonitorPage } from "./MonitorPage";

type Health = components["schemas"]["MonitorHealth"];
const snapshot: Health = {
  window: "24h", admission: "ready", as_of: 1700000000, available_from: 1699913600, status: "measured",
  dispatch: { active: 1, waiting: 3, paused: 1, unconfirmed: 0 },
  collecting: true, collection: { started_at: 1699900000, dropped: 0, failed_batches: 1, uncertain_commits: 0, sample_timeouts: 2 },
  requests: [{ backend: "codex", decided: 2, failed: 1, success: 1, timed: 1, failure_pct: 50,
    interrupted: 1, unconfirmed: 1, not_executed: 0, record_failed: 0, observed_time: 0, p50_ms: 1200, p95_ms: 1200 }],
  resources: { engine_pss_mb: { value: null, limited: true, sampled_at: 1699999000, status: "stale" } },
  failures: null, connectors: null,
};

function response(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status });
}

beforeEach(() => {
  useSessionStore.setState({ token: "t", identity: { user_id: "a", label: "Admin", is_admin: true } });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

it("shows request outcomes and expands diagnostics only on demand", async () => {
  const fetch = vi.fn(async (input: string) => {
    const params = new URL(input).searchParams;
    if (params.get("window") === "7d") {
      return response({ ...snapshot, window: "7d", requests: [{ ...snapshot.requests[0], backend: "claude-code" }] });
    }
    return response({ ...snapshot, failures: params.has("failures")
      ? [{ backend: "codex", kind: "timeout", n: 1, last_seen: snapshot.as_of }] : null,
      connectors: params.has("connectors") ? [
        { installation: "mixed", n: 2, ok_n: 1, success_pct: 50, avg_ms: 300, max_ms: 500,
          last_seen: snapshot.as_of, legacy_failure_samples: 1 },
        { installation: "old", n: 0, ok_n: 0, success_pct: null, avg_ms: null, max_ms: null,
          last_seen: null, legacy_failure_samples: 7 },
      ] : null });
  });
  vi.stubGlobal("fetch", fetch);
  render(<MonitorPage />);
  expect(await screen.findByText("Accepting requests")).toBeTruthy();
  expect(fetch.mock.calls[0][0]).toBe(location.origin + "/api/monitor/health?window=24h");
  expect(screen.getByText("50.0%")).toBeTruthy();
  expect(screen.getByText(/stale/i)).toBeTruthy();
  expect(screen.queryByText(/Recent Codex turns|event samples|TPS/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Failure categories" }));
  expect(await screen.findByText("Timeout")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Connector requests" }));
  expect(await screen.findByText("mixed")).toBeTruthy();
  expect(screen.getByText("300ms")).toBeTruthy();
  expect(screen.getByText("old").closest("tr")!.textContent).toContain("——");
  fireEvent.click(screen.getByRole("button", { name: "7d" }));
  expect(fetch.mock.calls.at(-1)![0]).toContain("window=7d");
  expect(await screen.findByText("Claude Code")).toBeTruthy();
  expect(screen.queryByText("Codex")).toBeNull();
  expect(screen.queryByText("mixed")).toBeNull();
});

it("separates empty history from unavailable storage and keeps current dispatch visible", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response({ ...snapshot, requests: [], status: "missing" }))
    .mockResolvedValueOnce(response({ ...snapshot, requests: [], collecting: false, status: "unavailable" })));
  render(<MonitorPage />);
  await screen.findByText("No requests observed in this window.");
  fireEvent.click(screen.getByLabelText("Refresh"));
  await screen.findByText("Request history temporarily unavailable.");
  expect(screen.getByText("Accepting requests")).toBeTruthy();
  expect(screen.getByText("Waiting messages")).toBeTruthy();
  expect(screen.getByText("Metrics storage unavailable")).toBeTruthy();
});

it("keeps the coverage boundary when a partially retained window is empty", async () => {
  const start = snapshot.as_of - 3 * 86400;
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response(snapshot))
    .mockResolvedValueOnce(response({ ...snapshot, window: "7d", requests: [], available_from: start, status: "partial" })));
  render(<MonitorPage />);
  await screen.findByText("Codex");
  fireEvent.click(screen.getByRole("button", { name: "7d" }));
  await screen.findByText(/No requests observed/);
  expect(screen.getByText("Coverage starts " + new Date(start * 1000).toLocaleString())).toBeTruthy();
});

it.each(["headers", "body", "ready"])("releases a stalled %s read and rejects late results", async stage => {
  vi.useFakeTimers();
  const slow = deferred<Response>();
  const fetch = vi.fn();
  if (stage === "ready") fetch.mockResolvedValueOnce(response({}, 503));
  if (stage === "body") fetch.mockResolvedValueOnce({ ok: true, status: 200, json: () => slow.promise.then(r => r.json()) });
  else fetch.mockReturnValueOnce(slow.promise);
  fetch.mockImplementation(async () => response(snapshot));
  vi.stubGlobal("fetch", fetch);
  await act(async () => { render(<MonitorPage />); });
  const signal = fetch.mock.calls.at(-1)![1].signal;
  await act(() => vi.advanceTimersByTimeAsync(12000));
  expect(signal.aborted).toBe(true);
  expect(screen.getByLabelText("Refresh").hasAttribute("disabled")).toBe(false);
  expect(screen.getByText("Admission unknown")).toBeTruthy();
  await act(() => vi.advanceTimersByTimeAsync(3000));
  expect(screen.getByText("Codex")).toBeTruthy();
  await act(async () => slow.resolve(stage === "ready" ? response({ status: "stopping" }, 503)
    : response({ ...snapshot, admission: "fatal", requests: [] })));
  expect(screen.getByText("Accepting requests")).toBeTruthy();
  expect(screen.getByText("Codex")).toBeTruthy();
});

it("discards delayed details after collapse and a prior page after reopening", async () => {
  const detail = deferred<Health>();
  const prior = deferred<Health>();
  const fetch = vi.fn().mockResolvedValueOnce(response(snapshot))
    .mockResolvedValueOnce({ ok: true, status: 200, json: () => detail.promise })
    .mockResolvedValueOnce(response(snapshot))
    .mockResolvedValueOnce({ ok: true, status: 200, json: () => prior.promise })
    .mockResolvedValueOnce(response(snapshot));
  vi.stubGlobal("fetch", fetch);
  const first = render(<MonitorPage />);
  await screen.findByText("Codex");
  const toggle = screen.getByRole("button", { name: "Connector requests" });
  await act(async () => fireEvent.click(toggle));
  await act(async () => fireEvent.click(toggle));
  await act(async () => detail.resolve({ ...snapshot, requests: [] }));
  expect(screen.getByText("Codex")).toBeTruthy();
  await act(async () => fireEvent.click(screen.getByLabelText("Refresh")));
  first.unmount();
  render(<MonitorPage />);
  await screen.findByText("Codex");
  await act(async () => prior.resolve({ ...snapshot, requests: [] }));
  expect(screen.getByText("Codex")).toBeTruthy();
});

it("replaces ready immediately when admission closes, including a 503 readiness response", async () => {
  const ready = deferred<Response>();
  const fetch = vi.fn().mockResolvedValueOnce(response(snapshot)).mockResolvedValueOnce(response({}, 503))
    .mockReturnValueOnce(ready.promise).mockResolvedValueOnce(response({}, 503)).mockRejectedValueOnce(Error("offline"));
  vi.stubGlobal("fetch", fetch);
  render(<MonitorPage />);
  await screen.findByText("Accepting requests");
  fireEvent.click(screen.getByLabelText("Refresh"));
  await screen.findByText("Admission unknown");
  expect(fetch.mock.calls.at(-1)![0]).toBe(location.origin + "/ready");
  expect(screen.queryByText("Accepting requests")).toBeNull();
  ready.resolve(response({ status: "stopping" }, 503));
  expect(await screen.findByText("Stopping")).toBeTruthy();
  expect(screen.queryByText("Codex")).toBeNull();
  fireEvent.click(screen.getByLabelText("Refresh"));
  await screen.findByText("Admission unknown");
  expect(screen.queryByText("Stopping")).toBeNull();
});

it("retains a dated snapshot on network failure and removes it on access loss", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response(snapshot))
    .mockRejectedValueOnce(Error("unavailable")).mockResolvedValueOnce(response({}, 403)));
  render(<MonitorPage />);
  await screen.findByText("Codex");
  fireEvent.click(screen.getByLabelText("Refresh"));
  await screen.findByText(/Last successful read/);
  expect(screen.getByText("Codex")).toBeTruthy();
  fireEvent.click(screen.getByLabelText("Refresh"));
  await screen.findByText(/Administrator access required/);
  expect(screen.queryByText("Codex")).toBeNull();
});

it("does not revive a previous generation on return or after late body parsing", async () => {
  const body = deferred<Health>();
  const json = vi.fn(() => body.promise);
  const fetch = vi.fn().mockResolvedValueOnce(response(snapshot))
    .mockResolvedValueOnce({ ok: true, status: 200, json }).mockReturnValue(new Promise(() => {}));
  vi.stubGlobal("fetch", fetch);
  render(<MonitorPage />);
  await screen.findByText("Codex");
  await act(async () => { fireEvent.click(screen.getByLabelText("Refresh")); });
  expect(json).toHaveBeenCalledOnce();
  act(() => useSessionStore.setState({ accountGeneration: 2, token: "different" }));
  act(() => useSessionStore.setState({ accountGeneration: 3, token: "t" }));
  await act(async () => body.resolve(snapshot));
  expect(screen.queryByText("Codex")).toBeNull();
  expect(screen.getByLabelText("Refresh").hasAttribute("disabled")).toBe(true);
});

it("skips overlapping ticks and discards a hidden read before immediate resume", async () => {
  vi.useFakeTimers();
  const visibility = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  const slow = deferred<Response>();
  const fetch = vi.fn().mockReturnValueOnce(slow.promise).mockImplementation(async () => response(snapshot));
  vi.stubGlobal("fetch", fetch);
  render(<MonitorPage />);
  await act(() => vi.advanceTimersByTimeAsync(5000));
  expect(fetch).toHaveBeenCalledTimes(1);
  visibility.mockReturnValue("hidden");
  fireEvent(document, new Event("visibilitychange"));
  expect(fetch.mock.calls[0][1].signal.aborted).toBe(true);
  await act(() => vi.advanceTimersByTimeAsync(5000));
  expect(fetch).toHaveBeenCalledTimes(1);
  visibility.mockReturnValue("visible");
  await act(async () => { fireEvent(document, new Event("visibilitychange")); });
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => slow.resolve(response({}, 403)));
  expect(screen.getByText("Codex")).toBeTruthy();
  await act(() => vi.advanceTimersByTimeAsync(5000));
  expect(fetch).toHaveBeenCalledTimes(3);
});

it("keeps anonymous connector rows distinct across refresh and sorting", async () => {
  const warn = vi.spyOn(console, "error").mockImplementation(() => {});
  const connectors = [
    { installation: null, n: 2, ok_n: 1, success_pct: 50, avg_ms: 100, max_ms: 200, last_seen: 1000, legacy_failure_samples: 0 },
    { installation: null, n: 1, ok_n: 1, success_pct: 100, avg_ms: 50, max_ms: 50, last_seen: 1001, legacy_failure_samples: 0 },
  ];
  const named = { ...connectors[0], installation: "unknown-0", avg_ms: 75 };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response(snapshot))
    .mockResolvedValueOnce(response({ ...snapshot, connectors: [...connectors, named] }))
    .mockResolvedValueOnce(response({ ...snapshot, connectors: [named, connectors[1], connectors[0], connectors[0]] })));
  try {
    render(<MonitorPage />);
    fireEvent.click(await screen.findByRole("button", { name: "Connector requests" }));
    const first = (await screen.findByText("100ms")).closest("tr");
    expect(screen.getAllByText("Unknown")).toHaveLength(2);
    await act(async () => fireEvent.click(screen.getByLabelText("Refresh")));
    expect(screen.getAllByText("Unknown")).toHaveLength(3);
    expect(screen.getAllByText("Unknown")[1].closest("tr")).toBe(first);
    expect(screen.getAllByText("unknown-0")).toHaveLength(1);
    expect(warn.mock.calls.flat().join(" ")).not.toMatch(/same key|unique "key"/i);
  } finally {
    warn.mockRestore();
  }
});
