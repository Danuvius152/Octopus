import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { components } from "../api/contracts";
import { useSessionStore } from "../stores/sessionStore";
import { deferred } from "../test-support/deferred";
import { UsagePage } from "./UsagePage";

const start = 1800000000;
type Source = components["schemas"]["QuotaSource"];
const source: Source = {
  shared: true, backend: "codex", status: "measured", reason: null, sampled_at: start,
  can_refresh: true, needs_refresh: false, retry_after: 0, busy: false, exit_failed: false,
  windows: [{ pool: "Codex", window: "5h", remaining_pct: 60, reset_at: null, limited: false }],
};
const snapshot = (...sources: Source[]) => ({ sources, now: Date.now() / 1000 });
const reply = (data: unknown) => new Response(JSON.stringify(data));
const read = vi.fn<() => Promise<Response>>();
const post = vi.fn<(body: string) => Promise<Response>>();
const tick = (ms: number) => act(async () => vi.advanceTimersByTimeAsync(ms));
const show = async () => { await act(async () => { render(<UsagePage />); }); };
const click = () => fireEvent.click(screen.getByRole("button", { name: "Refresh quotas" }));
function visible(value: boolean) {
  Object.defineProperty(document, "hidden", { configurable: true, value: !value });
  fireEvent(document, new Event("visibilitychange"));
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.setSystemTime(start * 1000);
  useSessionStore.setState({ token: "t", identity: { user_id: "a", label: "Member", is_admin: false } });
  useSessionStore.getState().openManage("usage");
  read.mockReset().mockImplementation(async () => reply(snapshot(source)));
  post.mockReset().mockImplementation(async () => reply({ operations: [] }));
  vi.stubGlobal("fetch", async (url: string, init: RequestInit) => {
    if (url.endsWith("/quotas")) return read();
    if (url.endsWith("/quotas/refresh")) return post(String(init.body));
    return new Response(null, { status: 503 });
  });
});

afterEach(() => {
  cleanup();
  Reflect.deleteProperty(document, "hidden");
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("polls only local readings and revalidates after hiding without reopening", async () => {
  await show();
  expect(screen.getByText("60%")).toBeTruthy();
  fireEvent.click(screen.getByText("30d"));
  await tick(15000);
  expect(read).toHaveBeenCalledTimes(4);
  visible(false);
  await tick(10000);
  expect(read).toHaveBeenCalledTimes(4);
  expect(screen.queryByText("60%")).toBeNull();
  read.mockResolvedValueOnce(reply(snapshot({ ...source, windows: [], needs_refresh: true })));
  await act(async () => visible(true));
  expect(read).toHaveBeenCalledTimes(5);
  expect(post).not.toHaveBeenCalled();
  expect(screen.queryByText("60%")).toBeNull();
});

it("opens missing sources once, polls during POST and rejects a late body after confirmation", async () => {
  const late = deferred<unknown>();
  const sent = deferred<Response>();
  read.mockResolvedValueOnce(reply(snapshot({ ...source, windows: [], needs_refresh: true })))
    .mockResolvedValueOnce({ ok: true, json: () => late.promise } as Response);
  post.mockReturnValueOnce(sent.promise);
  await show();
  expect(post).toHaveBeenCalledWith('{"mode":"open"}');
  await tick(5000);
  expect(read).toHaveBeenCalledTimes(2);
  await act(async () => sent.resolve(reply({ operations: [] })));
  expect(read).toHaveBeenCalledTimes(3);
  await act(async () => late.resolve(snapshot({ ...source,
    windows: [{ ...source.windows[0], remaining_pct: 12 }] })));
  expect(screen.getByText("60%")).toBeTruthy();
  expect(screen.queryByText("12%")).toBeNull();
  await act(async () => { click(); });
  expect(post).toHaveBeenLastCalledWith('{"mode":"manual"}');
  expect(read).toHaveBeenCalledTimes(4);
});

it("ages readings and withdraws reset values even during a slow poll", async () => {
  read.mockResolvedValueOnce(reply(snapshot(
    { ...source, shared: false, label: "Office", sampled_at: start - 298 },
    { ...source, shared: false, label: "Office", windows: [{ ...source.windows[0], remaining_pct: 75, reset_at: start + 6 }] },
    { ...source, backend: "antigravity-cli", windows: [{ ...source.windows[0], pool: "Gemini", remaining_pct: 100 }] },
  ))).mockReturnValueOnce(deferred<Response>().promise);
  await show();
  expect(screen.getByText("Codex · Office (1)")).toBeTruthy();
  expect(screen.getByText("Codex · Office (2)")).toBeTruthy();
  expect(screen.getByText("AGY · Shared")).toBeTruthy();
  expect(screen.getByText("100%")).toBeTruthy();
  expect(screen.queryByText("Stale reading")).toBeNull();
  await tick(2000);
  expect(screen.getByText("Stale reading")).toBeTruthy();
  await tick(4000);
  expect(screen.queryByText("75%")).toBeNull();
  expect(screen.getByText("60%")).toBeTruthy();
  await tick(4000);
  expect(screen.queryByText("60%")).toBeNull();
  expect(post).not.toHaveBeenCalled();
});

it.each(["timeout", "hidden", "credential", "reopen", "account"])(
  "discards an unconfirmed GET body after %s", async event => {
    const body = deferred<unknown>();
    read.mockResolvedValueOnce(reply(snapshot(source)))
      .mockResolvedValueOnce({ ok: true, json: () => body.promise } as Response)
      .mockImplementation(async () => reply(snapshot()));
    await show();
    await tick(5000);
    expect(screen.getByText("60%")).toBeTruthy();
    if (event === "timeout") await tick(5000);
    if (event === "hidden") visible(false);
    if (event === "credential") {
      await act(async () => {
        const { modelCredentials } = await import("../lib/modelCredentials");
        await modelCredentials.authenticationExpired();
      });
    }
    const store = useSessionStore.getState();
    if (event === "reopen") await act(async () => { store.showChat(); store.openManage("usage"); });
    if (event === "account") await act(async () => {
      for (const user_id of ["b", "a"]) {
        store.setIdentity({ user_id, label: user_id, is_admin: false });
        store.openManage("usage");
      }
    });
    expect(screen.queryByText("60%")).toBeNull();
    await act(async () => body.resolve(snapshot(source)));
    expect(screen.queryByText("60%")).toBeNull();
    expect(post).not.toHaveBeenCalled();
  });

it("clears readings when access is revoked during manual refresh", async () => {
  const late = deferred<Response>();
  post.mockReturnValueOnce(late.promise);
  await show();
  click();
  read.mockResolvedValueOnce(new Response(null, { status: 401 }));
  await tick(5000);
  await act(async () => late.resolve(reply({ operations: [] })));
  expect(screen.getByText("Sign in to view usage.")).toBeTruthy();
  expect(screen.queryByText("60%")).toBeNull();
  expect(read).toHaveBeenCalledTimes(2);
});

it("never applies a late refresh receipt after a local login change", async () => {
  const late = deferred<Response>();
  post.mockReturnValueOnce(late.promise);
  await show();
  click();
  read.mockResolvedValueOnce(reply(snapshot({ ...source, windows: [{ ...source.windows[0], remaining_pct: 33 }] })));
  await act(async () => {
    const { modelCredentials } = await import("../lib/modelCredentials");
    await modelCredentials.loginCompleted();
  });
  await act(async () => late.resolve(new Response(null, { status: 401 })));
  expect(screen.getByText("33%")).toBeTruthy();
  expect(post).toHaveBeenCalledTimes(1);
  expect(read).toHaveBeenCalledTimes(2);
});

it("reports a transport failure only until a new GET confirms the view", async () => {
  post.mockResolvedValueOnce(new Response(null, { status: 503 }));
  await show();
  const confirmation = deferred<Response>();
  read.mockReturnValueOnce(confirmation.promise);
  await act(async () => { click(); });
  expect(screen.getByText("Quota refresh could not be confirmed.")).toBeTruthy();
  expect(screen.getByText("60%")).toBeTruthy();
  await act(async () => confirmation.resolve(reply(snapshot(source))));
  expect(screen.queryByText("Quota refresh could not be confirmed.")).toBeNull();
});

it("does not attach a POST timeout to a later poll and still confirms by GET", async () => {
  post.mockReturnValueOnce(deferred<Response>().promise);
  await show();
  click();
  await tick(29999);
  expect(read).toHaveBeenCalledTimes(6);
  await tick(1);
  expect(read.mock.calls.length).toBeGreaterThan(6);
  expect(screen.getByText("60%")).toBeTruthy();
  expect(screen.queryByText("Quota refresh could not be confirmed.")).toBeNull();
  expect(screen.getByRole("button", { name: "Refresh quotas" }).hasAttribute("disabled")).toBe(false);
});

it("distinguishes an unconfirmed process exit from temporary capacity", async () => {
  read.mockResolvedValueOnce(reply(snapshot({ ...source, can_refresh: false, exit_failed: true })));
  await show();
  expect(screen.getByText(/Contact the administrator/)).toBeTruthy();
  expect(screen.queryByText(/try again later/)).toBeNull();
  expect(screen.getByRole("button", { name: "Refresh quotas" }).hasAttribute("disabled")).toBe(true);
});

it.each(["before", "after"])("drops an old refresh failure %s a remote login replacement", async order => {
  const late = deferred<Response>();
  post.mockReturnValueOnce(late.promise);
  await show();
  click();
  const fail = () => act(async () => late.resolve(new Response(null, { status: 503 })));
  if (order === "before") await fail();
  read.mockImplementation(async () => reply(snapshot({
    ...source, windows: [{ ...source.windows[0], remaining_pct: 33 }],
  })));
  await tick(5000);
  expect(screen.getByText("33%")).toBeTruthy();
  if (order === "after") {
    read.mockReturnValueOnce(deferred<Response>().promise);
    await fail();
  }
  expect(screen.queryByText("Quota refresh could not be confirmed.")).toBeNull();
});

it("ignores an old POST body that fails after the sign-in changes", async () => {
  const late = deferred<unknown>();
  const started = vi.fn(() => late.promise);
  post.mockResolvedValueOnce({ ok: true, json: started } as unknown as Response);
  await show();
  await act(async () => { click(); });
  expect(started).toHaveBeenCalledOnce();
  read.mockResolvedValueOnce(reply(snapshot({ ...source, windows: [{ ...source.windows[0], remaining_pct: 33 }] })));
  await act(async () => {
    const { modelCredentials } = await import("../lib/modelCredentials");
    await modelCredentials.loginCompleted();
  });
  await act(async () => late.reject(Error("old body")));
  expect(screen.getByText("33%")).toBeTruthy();
  expect(screen.queryByText("Quota refresh could not be confirmed.")).toBeNull();
  expect(read).toHaveBeenCalledTimes(2);
});

it("shows a delayed failure from the next authorized poll after a pending receipt", async () => {
  post.mockResolvedValueOnce(reply({ operations: [
    { status: "pending", retry_after: 15 }, { status: "cooldown", retry_after: 1 },
  ] }));
  await show();
  await act(async () => { click(); });
  expect(screen.queryByText("Refresh failed")).toBeNull();
  read.mockResolvedValueOnce(reply(snapshot({ ...source, status: "stale", reason: "failed", needs_refresh: true })));
  await tick(5000);
  expect(screen.getByText("Refresh failed")).toBeTruthy();
  expect(screen.getByText("Stale reading")).toBeTruthy();
  expect(screen.getByText("60%")).toBeTruthy();
  await tick(5000);
  expect(screen.queryByText("Refresh failed")).toBeNull();
  expect(post).toHaveBeenCalledOnce();
});
