import { WikiJobCards } from "./WikiJobCards";
import { controlWikiJob } from "../lib/wikiJobs";
import { handleWsMessage } from "../hooks/useWebSocket";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { WikiJobDetails } from "./WikiJobDetails";
import { wikiJob } from "../lib/wikiJobs.fixture";
import { useSessionStore } from "../stores/sessionStore";
import { deferred } from "../test-support/deferred";

const unavailable = vi.fn();
const dialogProps = { close: vi.fn(), setUnavailable: unavailable, check: vi.fn() };
const detail = (overrides: Record<string, unknown> = {}) => ({
  job_id: "job-1", vault_id: "vault-1", state_version: 1,
  attempt: 1, current_attempt: 1, attempts: [1], status: "running",
  settlement_phase: "none", error: null, items: [], outputs: [], next_offset: null,
  actions: { verify: false, retry: false, readmit: false, blocked_reason: null },
  ...overrides,
});
const saved = { receipt_id: "receipt", path: "Library/note.md", operation: "publish", status: "applied", reason: "Saved" };

beforeEach(() => {
  useSessionStore.setState(useSessionStore.getInitialState(), true);
  useSessionStore.setState({ token: "test-token", dispatchGeneration: "test-service" });
  unavailable.mockClear();
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("refreshes open details at the card version boundary and ignores an older response", async () => {
  const old = deferred<Response>();
  const fetcher = vi.fn().mockImplementationOnce(() => old.promise).mockResolvedValue(Response.json(detail({
    status: "completed", state_version: 2, outputs: [{ ...saved, readback_status: "unverified" }],
    actions: { verify: true, retry: false, readmit: false, blocked_reason: null },
  })));
  vi.stubGlobal("fetch", fetcher);
  const view = render(<WikiJobDetails card={wikiJob({ state_version: 1 })} sessionId="s" {...dialogProps} />);
  view.rerender(<WikiJobDetails card={wikiJob({ status: "completed", state_version: 2 })} sessionId="s" {...dialogProps} />);
  await screen.findByText("Historical output");
  expect(screen.getByText("Output readback unverified")).toBeTruthy();
  expect(screen.getByText("Verify saved result and index")).toBeTruthy();
  await act(async () => old.resolve(Response.json(detail({ error: "stale failure" }))));
  expect(screen.queryByText("stale failure")).toBeNull();
  expect(screen.getByText("Historical output")).toBeTruthy();
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it("follows the latest attempt until the user explicitly selects a historical attempt", async () => {
  const fetcher = vi.fn(async (url: string) => Response.json(detail({
    state_version: 3, attempt: Number(new URL(url).searchParams.get("attempt")), current_attempt: 3, attempts: [1, 2, 3],
  })));
  vi.stubGlobal("fetch", fetcher);
  const view = render(<WikiJobDetails card={wikiJob({ attempt: 1 })} sessionId="s" {...dialogProps} />);
  await screen.findByLabelText("Maintenance attempt");
  view.rerender(<WikiJobDetails card={wikiJob({ attempt: 2, state_version: 2 })} sessionId="s" {...dialogProps} />);
  await waitFor(() => expect(screen.getByLabelText("Maintenance attempt")).toHaveValue("2"));
  fireEvent.change(screen.getByLabelText("Maintenance attempt"), { target: { value: "1" } });
  await waitFor(() => expect(screen.getByLabelText("Maintenance attempt")).toHaveValue("1"));
  view.rerender(<WikiJobDetails card={wikiJob({ attempt: 3, state_version: 3 })} sessionId="s" {...dialogProps} />);
  await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(4));
  await waitFor(() => expect(screen.getByLabelText("Maintenance attempt")).toHaveValue("1"));
  expect(new URL(fetcher.mock.calls[3][0]).searchParams.get("attempt")).toBe("1");
});

it.each([2, 6, 7])("discards mixed versions and protects historical text when a restart returns v%i", async (restart) => {
  const offsets: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.includes("/outputs/")) return Response.json({ view: "history", content: "Saved text", next_start: null });
    const offset = new URL(url).searchParams.get("offset")!;
    offsets.push(offset);
    const version = [3, 6, restart, 7, 7][offsets.length - 1];
    return Response.json(detail({ state_version: version, actions: { verify: true },
      outputs: [{ ...saved, receipt_id: String(offsets.length), reason: `Evidence ${offsets.length}` }],
      next_offset: offset === "0" ? 1 : null }));
  }));
  render(<WikiJobDetails card={wikiJob({ state_version: 2 })} sessionId="s" {...dialogProps} />);
  fireEvent.click(await screen.findByText("Historical output"));
  await screen.findByText("Saved text");
  await act(async () => { fireEvent.click(screen.getByText("More task evidence")); });
  expect(offsets).toEqual(["0", "1", "0"]);
  expect(screen.queryByText("Evidence 1")).toBeNull();
  expect(screen.queryByText("Evidence 2")).toBeNull();
  if (restart !== 6) {
    expect(screen.queryByText("Verify saved result and index")).toBeNull();
    fireEvent.click(screen.getByText("Refresh task details"));
    await screen.findByText("Evidence 4");
    fireEvent.click(screen.getByText("More task evidence"));
    await screen.findByText("Evidence 5");
    expect(screen.getByText("Evidence 4")).toBeVisible();
  } else {
    expect(screen.getByText("Evidence 3")).toBeVisible();
  }
  expect(screen.getByText("Saved text")).toBeVisible();
});

it("does not revive controls below a discarded continuation's version on manual refresh", async () => {
  const versions = [6, 8, 7, 7, 8];
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(detail({
    state_version: versions.shift(), actions: { verify: true }, next_offset: 1,
  }))));
  render(<WikiJobDetails card={wikiJob({ state_version: 2 })} sessionId="s" {...dialogProps} />);
  fireEvent.click(await screen.findByText("More task evidence"));
  fireEvent.click(await screen.findByText("Refresh task details"));
  await screen.findByText(/older than the last observed version/);
  expect(screen.queryByText("Verify saved result and index")).toBeNull();
  fireEvent.click(screen.getByText("Refresh task details"));
  expect(await screen.findByText("Verify saved result and index")).toBeEnabled();
  expect(versions).toHaveLength(0);
});

it("does not let an old evidence page replace refreshed details or mark them unavailable", async () => {
  const page = deferred<Response>();
  const fetcher = vi.fn(async (url: string) => {
    if (new URL(url).searchParams.get("offset") === "1") return page.promise;
    return Response.json(detail({ next_offset: 1 }));
  });
  vi.stubGlobal("fetch", fetcher);
  const view = render(<WikiJobDetails card={wikiJob()} sessionId="s" {...dialogProps} />);
  fireEvent.click(await screen.findByText("More task evidence"));
  fetcher.mockImplementation(async () => Response.json(detail({ state_version: 2, outputs: [saved] })));
  view.rerender(<WikiJobDetails card={wikiJob({ state_version: 2 })} sessionId="s" {...dialogProps} />);
  await screen.findByText("Historical output");
  await act(async () => page.resolve(Response.json({ detail: "gone" }, { status: 404 })));
  expect(screen.getByText("Historical output")).toBeTruthy();
  expect(unavailable).not.toHaveBeenCalled();
});

it.each([
  ["verify", "Verify saved result and index"],
  ["retry", "Continue unfinished work"],
  ["readmit", "Re-admit selected scope"],
])("submits %s without randomUUID and reuses its identity after a lost response", async (action, button) => {
  const random = vi.fn((bytes: Uint8Array) => {
    bytes.fill(17);
    return bytes;
  });
  vi.stubGlobal("crypto", { getRandomValues: random });
  const card = wikiJob({ status: "failed" });
  const posts: Record<string, unknown>[] = [];
  const paths: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      paths.push(url);
      posts.push(JSON.parse(String(init.body)));
      if (posts.length === 1) throw new TypeError("lost response");
      return Response.json({});
    }
    if (url.includes("/details")) return Response.json(detail({
      actions: { verify: true, retry: true, readmit: true, blocked_reason: null },
    }));
    return Response.json([card]);
  }));
  const dialog = <WikiJobDetails card={card} sessionId="s" {...dialogProps} />;
  const view = render(dialog);
  fireEvent.click(await screen.findByText(button));
  await screen.findByText(/lost response.*Acceptance is unconfirmed/);
  view.unmount();
  render(dialog);
  const retry = await screen.findByText(button);
  expect(posts).toHaveLength(1);
  fireEvent.click(retry);
  await waitFor(() => expect(posts).toHaveLength(2));
  expect(posts[0]).toEqual(posts[1]);
  expect(paths.every((path) => path.endsWith(`/${action}`))).toBe(true);
  expect(posts[0].operation_id).toMatch(/^[a-f\d-]{36}$/);
  expect(random).toHaveBeenCalledTimes(1);
});

it.each(["history", "current", "error"])("finishes the %s output read after confirmation refreshes details", async (kind) => {
  const confirmation = deferred<Response>(), result = deferred<Response>();
  const card = wikiJob();
  let details = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") return Response.json({});
    if (url.includes("/outputs/")) return result.promise;
    if (url.includes("/details")) {
      details++;
      return Response.json(detail({ outputs: [{ ...saved, current_path: saved.path }], actions: { verify: true } }));
    }
    return confirmation.promise;
  }));
  render(<WikiJobDetails card={card} sessionId="s" {...dialogProps} />);
  fireEvent.click(await screen.findByText("Verify saved result and index"));
  await screen.findByText(/Verification request accepted/);
  const button = screen.getByText(kind === "current" ? "Open current text" : "Historical output");
  fireEvent.click(button);
  await act(async () => confirmation.resolve(Response.json([card])));
  expect(details).toBe(2);
  expect(button).toBeDisabled();
  await act(async () => result.resolve(kind === "error" ? Response.json({ detail: "Output unavailable" }, { status: 503 })
    : Response.json({ view: kind, content: "Read after confirmation", next_start: null })));
  expect(screen.getByText(kind === "error" ? "Output unavailable" : "Read after confirmation")).toBeVisible();
  expect(button).toBeEnabled();
});

it("recovers detail evidence with GET alone and starts a fresh verification after acceptance", async () => {
  const ids: string[] = [];
  let lists = 0;
  let details = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") {
      ids.push(JSON.parse(String(init.body)).operation_id);
      return Response.json({ id: "job-1", attempt: 1 });
    }
    if (url.includes("/outputs/")) return Response.json({ view: "history", path: saved.path, content: "Saved text", next_start: null });
    if (!url.includes("/details")) { lists++; return Response.json([wikiJob()]); }
    if (++details === 2) return Response.json({ detail: "Readback failed" }, { status: 503 });
    return Response.json(detail({ outputs: [saved], actions: { verify: true, retry: false, readmit: false, blocked_reason: null } }));
  }));
  render(<WikiJobDetails card={wikiJob()} sessionId="s" {...dialogProps} />);
  const verify = await screen.findByText("Verify saved result and index");
  fireEvent.click(verify);
  await screen.findByText("Readback failed");
  expect(screen.getByRole("status")).toHaveTextContent("Verification request accepted for attempt 1.");
  fireEvent.click(screen.getByText("Historical output"));
  await screen.findByText("Saved text");
  await act(async () => { fireEvent.click(verify); });
  expect([ids.length, lists, details]).toEqual([1, 1, 2]);
  expect(verify).toBeDisabled();
  await act(async () => { fireEvent.click(screen.getByText("Refresh task details")); });
  expect(screen.queryByRole("alert")).toBeNull();
  expect([ids.length, lists, details]).toEqual([1, 1, 3]);
  expect(verify).toBeEnabled();
  await act(async () => { fireEvent.click(verify); });
  expect(ids).toHaveLength(2);
  expect(ids[1]).not.toBe(ids[0]);
});

it("shows operation ID failures in the dialog", async () => {
  vi.stubGlobal("crypto", {});
  const fetcher = vi.fn(async () => Response.json(detail({
    actions: { verify: true, retry: false, readmit: false, blocked_reason: null },
  })));
  vi.stubGlobal("fetch", fetcher);
  render(<WikiJobDetails card={wikiJob()} sessionId="s" {...dialogProps} />);
  fireEvent.click(await screen.findByText("Verify saved result and index"));
  expect((await screen.findByRole("alert")).textContent).toContain("Secure randomness is unavailable");
  expect(fetcher).toHaveBeenCalledTimes(1);
});

it.each([false, true])("retains the opened output when WS supersedes a page (completed: %s)", async (completed) => {
  const page = deferred<Response>(), list = deferred<Response>();
  const card = wikiJob({ state_version: 6, attempt: 2 });
  const posts: string[] = [];
  let lists = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") posts.push(url);
    if (url.includes("/outputs/")) return Response.json({ view: "history", content: "Saved text", next_start: null });
    if (!url.includes("/details")) return lists++ ? list.promise : Response.json([card]);
    const params = new URL(url).searchParams;
    if (params.get("offset") === "1") return page.promise;
    return Response.json(detail({ attempt: Number(params.get("attempt")), current_attempt: 2, attempts: [1, 2],
      state_version: lists > 1 ? 8 : 6, actions: { verify: true }, outputs: [saved], next_offset: 1 }));
  }));
  useSessionStore.setState({ activeSessionId: "s" });
  render(<WikiJobCards sessionId="s" />);
  fireEvent.click(await screen.findByText("Task details"));
  if (completed) fireEvent.change(await screen.findByLabelText("Maintenance attempt"), { target: { value: "1" } });
  fireEvent.click(await screen.findByText("Historical output"));
  await screen.findByText("Saved text");
  fireEvent.click(screen.getByText("More task evidence"));
  await act(async () => handleWsMessage({ type: "wiki_job_changed", session_id: "s", job_id: "job-1",
    vault_id: "vault-1", state_version: 8 }));
  expect(lists).toBe(2);
  if (completed) await act(async () => list.resolve(Response.json([{ ...card, status: "completed", state_version: 8 }])));
  await act(async () => page.resolve(Response.json(detail({ attempt: completed ? 1 : 2, current_attempt: 2,
    state_version: 6, error: "stale page", actions: { verify: true } }))));
  expect(screen.getByText("Saved text")).toBeVisible();
  expect(screen.queryByText("stale page")).toBeNull();
  if (completed) {
    expect(screen.getByLabelText("Maintenance attempt")).toHaveValue("1");
  } else {
    await act(async () => list.resolve(new Response("", { status: 503 })));
    for (const label of ["Verify saved result and index", "Cancel maintenance"]) {
      const button = screen.getByText(label);
      expect(button).toBeDisabled();
      fireEvent.click(button);
    }
    await expect(controlWikiJob("s", card, "verify")).rejects.toThrow(/Refresh/);
  }
  expect(posts).toEqual([]);
});
