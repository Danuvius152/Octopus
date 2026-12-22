import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ConnectorListRead } from "./connectorListRead";
import { useSessionStore } from "../stores/sessionStore";
import { deferred } from "../test-support/deferred";
import type { ListReadState } from "./listState";

function setupRead(
  fetchRows: (token: string, signal: AbortSignal) => Promise<string[]>,
  hooks: { onAccountChange?: () => void; onServiceChange?: () => void } = {},
) {
  const events: string[] = [];
  let rows: string[] = [];
  let state: Partial<ListReadState> = {};
  const listRead = new ConnectorListRead<string>({
    timeoutMessage: "List timed out after 30 seconds",
    invalidMessage: "Invalid list response",
    fallbackErrorMessage: "Could not load list",
    fetchRows,
    commitRows: (next) => {
      events.push(`commit:${next.join(",")}`);
      rows = next;
    },
    setReadState: (patch) => {
      events.push(`state:${patch.loading ?? ""}:${patch.stale ?? ""}:${patch.error ?? ""}`);
      state = { ...state, ...patch };
    },
    onAccountChange: () => {
      events.push("account_change");
      hooks.onAccountChange?.();
    },
    onServiceChange: () => {
      events.push("service_change");
      hooks.onServiceChange?.();
    },
  });
  return { listRead, events, getRows: () => rows, getState: () => state };
}

beforeEach(() => {
  vi.useFakeTimers();
  useSessionStore.setState({
    ...useSessionStore.getInitialState(),
    token: "acct-a",
    accountGeneration: useSessionStore.getState().accountGeneration + 1,
    dispatchGeneration: "svc-1",
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("ConnectorListRead", () => {
  it("coalesces overlapping refreshes and commits rows before resolving applied and clearing state", async () => {
    const d = deferred<string[]>();
    const fetchRows = vi.fn(() => d.promise);
    const { listRead, events, getRows, getState } = setupRead(fetchRows);

    const p1 = listRead.refresh();
    const p2 = listRead.refresh();
    expect(fetchRows).toHaveBeenCalledTimes(1);
    expect(p1).toBe(p2);

    d.resolve(["two", "one"]);
    const result = await p1;
    expect(result).toEqual({ state: "applied" });
    expect(getRows()).toEqual(["two", "one"]);
    expect(getState()).toMatchObject({ loaded: true, loading: false, stale: false, error: null });
    expect(events.findIndex((e) => e.startsWith("commit:"))).toBeLessThan(
      events.findIndex((e) => e === "state:false:false:"),
    );
  });

  it("cancels and ignores stale response/error when confirm replaces an in-flight read", async () => {
    const first = deferred<string[]>();
    const second = deferred<string[]>();
    const signals: AbortSignal[] = [];
    const fetchRows = vi.fn((_token: string, signal: AbortSignal) => {
      signals.push(signal);
      return signals.length === 1 ? first.promise : second.promise;
    });
    const { listRead, getRows, getState } = setupRead(fetchRows);

    const p1 = listRead.refresh();
    const p2 = listRead.confirm();
    expect(signals[0].aborted).toBe(true);
    expect(await p1).toEqual({ state: "pending" });

    second.resolve(["fresh"]);
    expect(await p2).toEqual({ state: "applied" });
    first.resolve(["stale"]);
    await Promise.resolve();
    expect(getRows()).toEqual(["fresh"]);
    expect(getState()).toMatchObject({ loading: false, stale: false, error: null });
  });

  it("times out after 30 seconds and ignores late responses", async () => {
    const d = deferred<string[]>();
    let capturedSignal!: AbortSignal;
    const { listRead, getRows, getState } = setupRead((_token, signal) => {
      capturedSignal = signal;
      return d.promise;
    });

    const p = listRead.refresh();
    await vi.advanceTimersByTimeAsync(30_000);
    expect(capturedSignal.aborted).toBe(true);
    expect(await p).toEqual({ state: "failed", message: "List timed out after 30 seconds" });
    expect(getState()).toMatchObject({ loading: false, stale: true, error: "List timed out after 30 seconds" });

    d.resolve(["too-late"]);
    await Promise.resolve();
    expect(getRows()).toEqual([]);
  });

  it("retires read on account ABA change and re-reads on service generation change", async () => {
    const d1 = deferred<string[]>();
    const d2 = deferred<string[]>();
    const d3 = deferred<string[]>();
    const queue = [d1, d2, d3];
    const fetchRows = vi.fn(() => queue.shift()!.promise);
    const onAccountChange = vi.fn();
    const onServiceChange = vi.fn();
    const { listRead, getRows, getState } = setupRead(fetchRows, { onAccountChange, onServiceChange });

    const p1 = listRead.refresh();
    useSessionStore.getState().setToken("acct-b");
    useSessionStore.getState().setToken("acct-a");
    expect(onAccountChange).toHaveBeenCalledTimes(2);
    expect(await p1).toEqual({ state: "obsolete" });
    d1.resolve(["old-acct-a"]);
    await Promise.resolve();
    expect(getRows()).toEqual([]);

    const p2 = listRead.refresh();
    useSessionStore.setState({ dispatchGeneration: "svc-2" });
    expect(onServiceChange).toHaveBeenCalledTimes(1);
    expect(await p2).toEqual({ state: "pending" });
    expect(fetchRows).toHaveBeenCalledTimes(3);

    d3.resolve(["svc-2-row"]);
    await Promise.resolve();
    await Promise.resolve();
    expect(getRows()).toEqual(["svc-2-row"]);
    expect(getState()).toMatchObject({ loaded: true, loading: false, stale: false, error: null });
  });
});
