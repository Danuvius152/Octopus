import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { components } from "../api/contracts";
import { useSessionStore } from "../stores/sessionStore";
import { deferred } from "../test-support/deferred";
import { UsagePage } from "./UsagePage";

// History tests drive their own response order. The independent poller is
// exercised with the full page in QuotaPanel.test.tsx.
vi.mock("./QuotaPanel", () => ({ QuotaPanel: () => null }));

type Row = components["schemas"]["UsageRow"];
const empty: Row = {
  label_status: null, collection_issues: [],
  label: null, backend: "claude-code", status: "missing", total_tokens: null, input_tokens: null, output_tokens: null,
  reasoning_tokens: null, cache_read_tokens: null, cache_write_tokens: null, cache_pct: null, usd: null,
  standard_usd: null, coverage: [], speeds: [], scopes: [], unpriced_reasons: [], first_output_ms: null, turn_ms: null,
};
const codex: Row = {
  ...empty, backend: "codex", status: "partial", total_tokens: 2350, input_tokens: 2000, output_tokens: 350,
  cache_read_tokens: 260, cache_pct: 26, cache_write_tokens: 0, usd: "0.250000000", standard_usd: "0.125000000",
  coverage: [{ unit: "response", observed: 3, cached: 2, timed: 2, totals: 3, priced: 2,
    parts: { input: 3, output: 3, read: 2, write: 3 } }],
  speeds: [{ backend: "codex", weighted: 25, latest: 20, latest_at: 1793512800, latest_ambiguous: true }],
  unpriced_reasons: ["Missing token breakdown"], turn_ms: 70000,
};
const snapshot: components["schemas"]["UsageSummary"] = {
  tz: "America/New_York", window: "today", group: "backend", start_utc: 1793509200, end_utc: 1793516400,
  collection_limited: false, truncated_by: "enabled", overview: [codex, empty, { ...empty, backend: "antigravity-cli" }],
  groups: [codex], buckets: [
    { start_utc: 1793509200, end_utc: 1793512800, offset_seconds: -14400, partial: false, total_tokens: 2350,
      usd: "0.250000000", standard_usd: codex.standard_usd, coverage: codex.coverage },
    { start_utc: 1793512800, end_utc: 1793516400, offset_seconds: -18000, partial: true, total_tokens: 0,
      usd: null, standard_usd: null, coverage: [
        { unit: "response", observed: 1, priced: 0, totals: 1, cached: 0, timed: 0, parts: {} }] },
  ],
};
const response = (data = snapshot, status = 200) => new Response(JSON.stringify(data), { status });
const refresh = () => fireEvent.click(screen.getByRole("button", { name: "Refresh usage" }));

beforeEach(() => {
  useSessionStore.setState({ token: "t", identity: { user_id: "a", label: "Member", is_admin: false } });
  useSessionStore.getState().openManage("usage");
});


it("distinguishes an empty window from a collection gap and marks incomplete totals", async () => {
  const gap = "Prompt usage is unverified for this AGY version.";
  const issue = "AGY prompt collection ended without complete evidence.";
  const agy: Row = { ...empty, backend: "antigravity-cli", status: "unsupported", collection_issues: [gap] };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({
    ...snapshot, overview: [codex, empty, agy],
    groups: [{ ...agy, label: "Example", status: "partial", total_tokens: 100, collection_issues: [issue],
      coverage: [{ unit: "prompt", observed: 1, totals: 1, timed: null, priced: 0, cached: 0, parts: {} }] }],
  })));
  render(<UsagePage />);
  const overview = within(await screen.findByRole("region", { name: "Overview" }));
  expect(overview.getAllByText("No observations")).toHaveLength(1);
  expect(overview.getByText(gap)).toBeTruthy();
  const details = within(screen.getByRole("region", { name: "Breakdown" }));
  expect(details.getByText("Tokens · partial")).toBeTruthy();
  fireEvent.click(details.getByText("Example"));
  expect(details.getByText(issue)).toBeTruthy();
});

it.each(["account", "reopen", "refresh", "window", "group", "focus", "timezone"])(
  "discards an old body and keeps the new loading state after %s changes", async change => {
    const body = deferred<typeof snapshot>();
    const next = deferred<Response>();
    const fetch = vi.fn().mockResolvedValueOnce({ ok: true, status: 200, json: () => body.promise })
      .mockReturnValueOnce(next.promise);
    vi.stubGlobal("fetch", fetch);
    await act(async () => { render(<UsagePage />); });
    const store = useSessionStore.getState();
    if (change === "account") {
      act(() => {
        for (const user_id of ["b", "a"]) {
          store.setIdentity({ user_id, label: user_id, is_admin: false });
          store.openManage("usage");
        }
      });
    } else if (change === "reopen") {
      act(() => { store.showChat(); store.openManage("usage"); });
    } else if (change === "refresh") refresh();
    else if (change === "focus") fireEvent.change(screen.getByLabelText("Focus backend"), { target: { value: "codex" } });
    else if (change === "timezone") {
      const options = Intl.DateTimeFormat().resolvedOptions();
      vi.spyOn(Intl.DateTimeFormat.prototype, "resolvedOptions").mockReturnValue({ ...options, timeZone: "Pacific/Chatham" });
      fireEvent.focus(window);
    } else fireEvent.click(screen.getByRole("button", { name: change === "group" ? /^agent$/i : "30d" }));
    expect(fetch).toHaveBeenCalledTimes(2);
    const params = new URL(fetch.mock.calls[1][0]).searchParams;
    if (change === "focus") expect(params.get("backend")).toBe("codex");
    if (change === "group") expect(params.get("group")).toBe("agent");
    if (change === "timezone") expect(params.get("tz")).toBe("Pacific/Chatham");
    if (change === "window") expect(params.get("window")).toBe("30d");
    await act(async () => body.resolve(snapshot));
    expect(screen.getByText("Loading usage…")).toBeTruthy();
    expect(screen.queryByText("Overview")).toBeNull();
    await act(async () => next.resolve(response({ ...snapshot, groups: [{ ...codex, label: "Current" }] })));
    expect(screen.getByText("Current")).toBeTruthy();
    expect(screen.queryByText("Loading usage…")).toBeNull();
  });

it.each([401, 403])("keeps only the current read on refresh failure, clears it at %s", async status => {
  const late = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response()).mockReturnValueOnce(late.promise)
    .mockRejectedValueOnce(Error("offline")).mockResolvedValueOnce(response(snapshot, status)));
  render(<UsagePage />);
  await screen.findByText("Overview");
  refresh();
  refresh();
  expect((await screen.findByRole("alert")).textContent).toContain("Last successful read");
  expect(screen.getByText("Overview")).toBeTruthy();
  refresh();
  await screen.findByText("Sign in to view usage.");
  await act(async () => late.resolve(response()));
  expect(screen.queryByText("Overview")).toBeNull();
  expect(screen.queryByText(/Last successful/)).toBeNull();
});

it("never restores a previous filter on failure and shows speeds by backend for one Agent", async () => {
  const mixed = { ...codex, label: "Ada", backend: null, speeds: [...codex.speeds,
    { backend: "claude-code" as const, weighted: null, latest: null, latest_at: null, latest_ambiguous: false }] };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response({ ...snapshot, groups: [mixed] }))
    .mockResolvedValueOnce(response(snapshot, 503)));
  render(<UsagePage />);
  fireEvent.click(await screen.findByText("Ada"));
  const detail = within(screen.getByRole("region", { name: "Breakdown" }));
  expect(detail.getByText(/Weighted 25 tok\/s/)).toBeTruthy();
  expect(detail.getByText(/Weighted —/)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "24h" }));
  await screen.findByText("Usage temporarily unavailable.");
  expect(screen.queryByText("Ada")).toBeNull();
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("opens personal history at 7d, expands coverage, and distinguishes repeated hours without a refetch", async () => {
  const fetch = vi.fn(async (_input: string) => response());
  vi.stubGlobal("fetch", fetch);
  render(<UsagePage />);
  const overview = within(await screen.findByRole("region", { name: "Overview" }));
  const params = new URL(fetch.mock.calls[0][0]).searchParams;
  expect(params.get("window")).toBe("7d");
  expect(params.get("tz")).toBe(Intl.DateTimeFormat().resolvedOptions().timeZone);
  expect(overview.getByText("26%")).toBeTruthy();
  expect(overview.getByText("25 tok/s")).toBeTruthy();
  expect(overview.getAllByText("No observations")).toHaveLength(2);
  expect(overview.getByText(/\$0\.25$/)).toBeTruthy();
  expect(overview.getByText("Includes standard-rate estimates for missing response tiers").closest("summary")).toBeTruthy();
  expect(overview.getByText(/API list prices.*actual charges.*subscription quotas/)).toBeTruthy();
  fireEvent.click(overview.getByText("Codex"));
  expect(overview.getByText(/Timing 2\/3/)).toBeTruthy();
  expect(overview.getByText(/total includes \$0\.125 estimated at standard rates.*response tier was missing/)).toBeTruthy();
  expect(overview.getByText("Missing token breakdown")).toBeTruthy();
  expect(overview.getByText("70 s")).toBeTruthy();
  expect(screen.getByRole("button", { name: /GMT-4.*2,350/ })).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "USD" }));
  expect(screen.getByRole("button", { name: /GMT-5.*partial.*—/ })).toBeTruthy();
  expect(screen.getByRole("button", { name: /GMT-4.*0.25.*2\/3 responses priced/ })).toBeTruthy();
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("explains missing TPS when Claude reports only a whole-turn clock", async () => {
  const clock: Row = { ...empty, status: "partial", turn_ms: 12000 };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response({ ...snapshot, overview: [clock] })));
  render(<UsagePage />);
  const overview = within(await screen.findByRole("region", { name: "Overview" }));
  fireEvent.click(overview.getByText("Claude Code"));
  expect(overview.getByText("12 s")).toBeTruthy();
  expect(overview.getByText(/TPS requires per-response timing/)).toBeTruthy();
  expect(overview.queryByText(/tok\/s|Timing \d/)).toBeNull();
});

it("keeps the overview and USD selection across focus changes, clears both on revocation", async () => {
  const pending = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response()).mockReturnValueOnce(pending.promise)
    .mockResolvedValueOnce(response()).mockResolvedValueOnce(response(snapshot, 403)));
  render(<UsagePage />);
  fireEvent.click(await screen.findByText("USD"));
  fireEvent.change(screen.getByLabelText("Focus backend"), { target: { value: "codex" } });
  expect(screen.getByText("Overview")).toBeTruthy();
  expect(screen.queryByRole("region", { name: "Breakdown" })).toBeNull();
  expect(screen.queryByText("Trend")).toBeNull();
  await act(async () => pending.resolve(response(snapshot, 503)));
  expect(screen.getByRole("alert").textContent).toContain("Last successful read");
  expect(screen.getByText("Overview")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: /^agent$/i }));
  expect(screen.getByText("Overview")).toBeTruthy();
  expect((await screen.findByRole("button", { name: "USD" })).getAttribute("aria-pressed")).toBe("true");
  refresh();
  await screen.findByText("Sign in to view usage.");
  expect(screen.queryByText("Overview")).toBeNull();
  expect(screen.queryByText("Trend")).toBeNull();
});

it.each(["headers", "body"])("recovers after stalled %s and ignores late completion", async stage => {
  vi.useFakeTimers();
  const slow = deferred<Response>();
  const fetch = vi.fn().mockReturnValueOnce(stage === "headers" ? slow.promise :
    Promise.resolve({ ok: true, json: () => slow.promise.then(r => r.json()) })).mockResolvedValueOnce(response());
  vi.stubGlobal("fetch", fetch);
  await act(async () => { render(<UsagePage />); });
  await act(async () => vi.advanceTimersByTimeAsync(30000));
  expect(fetch.mock.calls[0][1].signal.aborted).toBe(true);
  expect(screen.getByText("Usage temporarily unavailable.")).toBeTruthy();
  await act(async () => refresh());
  await act(async () => slow.resolve(response({ ...snapshot, groups: [{ ...codex, label: "Late" }] })));
  expect(screen.getByText("Overview")).toBeTruthy();
  expect(screen.queryByText("Late")).toBeNull();
});

it("distinguishes repeated measurement times and counts partial reasoning per model", async () => {
  const groups = [1, 2].map((n, i) => ({
    ...codex, label: "Model " + n, reasoning_tokens: 0,
    speeds: [{ ...codex.speeds[0], latest_at: snapshot.buckets[i].start_utc + 1800, latest_ambiguous: true }],
    coverage: [{ ...codex.coverage[0], parts: { input: 3, output: 3, reasoning: n } }],
  }));
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response({ ...snapshot, group: "model", groups })));
  render(<UsagePage />);
  const details = within(await screen.findByRole("region", { name: "Breakdown" }));
  for (const n of [1, 2]) {
    fireEvent.click(details.getByText("Model " + n));
    expect(details.getByText(new RegExp("1:30.*GMT-" + (3 + n)))).toBeTruthy();
    expect(details.getByText("Reasoning · " + n + "/3 responses")).toBeTruthy();
  }
});

it("keeps token coverage by unit separate from partial hours and price coverage on focus", async () => {
  const responses = { unit: "response" as const, observed: 2, totals: 1, priced: 1, cached: 0, timed: 0, parts: {} };
  const buckets = [
    { ...snapshot.buckets[0], total_tokens: 100, coverage: [responses], standard_usd: null },
    { ...snapshot.buckets[1], coverage: [
      { ...responses, priced: 0 },
      { unit: "result" as const, observed: 3, totals: 2, priced: 0, cached: 0, timed: null, parts: {} },
    ] },
  ];
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ ...snapshot, buckets })));
  render(<UsagePage />);
  const trend = within(await screen.findByRole("region", { name: "Trend" }));
  const latest = trend.getByRole("button", { name: /partial hour.*0 tokens.*1\/2 responses.*2\/3 results/ });
  expect(trend.getByText(latest.getAttribute("aria-label")!)).toBeTruthy();
  const complete = trend.getByRole("button", { name: /100 tokens.*1\/2 responses with totals/ });
  expect(complete.getAttribute("aria-label")).not.toContain("partial");
  fireEvent.focus(complete);
  expect(trend.getByText(complete.getAttribute("aria-label")!)).toBeTruthy();
  fireEvent.click(trend.getByText("USD"));
  expect(trend.getByText(/\$0.25.*1\/2 responses priced/)).toBeTruthy();
  fireEvent.focus(latest);
  expect(trend.getByText(/partial hour.*—.*0\/2 responses priced, 0\/3 results priced/)).toBeTruthy();
  expect(trend.queryByText(/with totals/)).toBeNull();
});

it("refreshes a partial day from unknown totals to a measured zero", async () => {
  const day = (total: number | null) => response({ ...snapshot, window: "7d", buckets: [{
    ...snapshot.buckets[1], total_tokens: total, coverage: [
      { unit: "response", observed: 2, totals: total === null ? 0 : 1, priced: 0, cached: 0, timed: 0, parts: {} },
    ],
  }] });
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(day(null)).mockResolvedValueOnce(day(0)));
  render(<UsagePage />);
  const trend = within(await screen.findByRole("region", { name: "Trend" }));
  expect(trend.getByText(/partial day · — · 0\/2 responses with totals/)).toBeTruthy();
  refresh();
  const point = await trend.findByRole("button", { name: /partial day · 0 tokens · 1\/2 responses with totals/ });
  expect(trend.getByText(point.getAttribute("aria-label")!)).toBeTruthy();
  expect(trend.queryByText(/0\/2 responses/)).toBeNull();
});

it("identifies estimates in otherwise equally priced trend points", async () => {
  const buckets = snapshot.buckets.map((b, i) => ({
    ...b, partial: false, coverage: codex.coverage, usd: codex.usd, standard_usd: i ? codex.usd : null,
  }));
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response({ ...snapshot, buckets })));
  render(<UsagePage />);
  fireEvent.click(await screen.findByText("USD"));
  const points = screen.getAllByRole("button", { name: /0.25.*2\/3 responses priced/ });
  expect(points).toHaveLength(2);
  expect(points[0].getAttribute("aria-label")).not.toContain("estimate");
  expect(points[1].getAttribute("aria-label")).toContain("Standard price estimate included · $0.25");
});

it("shows ordinary local dates, exact rounding, partial fields and separate model items", async () => {
  const named: Row = { ...codex, label: "Deleted Agent", backend: null, label_status: "named",
    usd: "9000000000.000001499", standard_usd: null,
    speeds: [{ ...codex.speeds[0], latest_at: snapshot.end_utc, latest_ambiguous: false }],
    coverage: [{ unit: "model_item", observed: 2, totals: 2, cached: 2, priced: 2, parts: { input: 2 } },
      { unit: "result", observed: 1, totals: 1, cached: 0, priced: 0, parts: {} }] };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response({ ...snapshot, window: "7d",
    buckets: [snapshot.buckets[0]], groups: [named, { ...named, label_status: "deleted", usd: "0.000000980" }] })));
  render(<UsagePage />);
  const details = within(await screen.findByRole("region", { name: "Breakdown" }));
  expect(screen.queryByRole("button", { name: /UTC|GMT/ })).toBeNull();
  expect(details.getByText("$9,000,000,000.000001")).toBeTruthy();
  expect(details.getByText("$0.000001")).toBeTruthy();
  fireEvent.click(details.getByText("Deleted Agent"));
  expect(details.getByText("Agent deleted")).toBeTruthy();
  expect(details.queryByText(/UTC|GMT/)).toBeNull();
  expect(details.getAllByText("Input · 2/2 model items, 0/1 results")).toHaveLength(2);
  expect(details.getAllByText("Model items")).toHaveLength(2);
  expect(details.getAllByText("Results")).toHaveLength(2);
  expect(details.getAllByText(/not reported or invalid/).length).toBeGreaterThan(0);
});

it("rounds decimal USD once and excludes invalid amounts from the trend scale", async () => {
  const groups = ["1.234567890123", "1.234567499999", "999.999999500001", "9007199254740993.0000015", "invalid"]
    .map(usd => ({ ...codex, label: usd, usd, standard_usd: null }));
  const amounts = ["0.25", "0.50", "0", "-1", "not-a-number", "", "1e3", "9".repeat(400)];
  const buckets = amounts.map((usd, i) => ({
    ...snapshot.buckets[0], start_utc: snapshot.start_utc + 86400 * i, usd, standard_usd: null,
  }));
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response({
    ...snapshot, window: "7d", buckets, groups,
  })));
  render(<UsagePage />);
  const details = within(await screen.findByRole("region", { name: "Breakdown" }));
  expect(details.getByText("$1.234568")).toBeTruthy();
  expect(details.getByText("$1.234567")).toBeTruthy();
  expect(details.getByText("$1,000.00")).toBeTruthy();
  expect(details.getByText("$9,007,199,254,740,993.000002")).toBeTruthy();
  expect(within(details.getByText("invalid").closest("summary")!).getByText("—")).toBeTruthy();
  const trend = within(screen.getByRole("region", { name: "Trend" }));
  fireEvent.click(trend.getByText("USD"));
  const points = trend.getAllByRole("button", { name: /responses priced/ });
  expect(points).toHaveLength(amounts.length);
  expect(points[0].querySelector("span")?.style.height).toBe("50%");
  expect(points[1].querySelector("span")?.style.height).toBe("100%");
  expect(points[2].getAttribute("aria-label")).toContain("$0.00");
  for (const point of points.slice(3)) {
    expect(point.getAttribute("aria-label")).toContain("—");
    expect(point.querySelector("span")).toBeNull();
  }
});
