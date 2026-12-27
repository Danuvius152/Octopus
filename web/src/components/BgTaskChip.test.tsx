/**
 * Renderer tests for BgTaskChip. Covers the four user-visible states
 * (running, completed, failed, cancelled), the on-mount fetch fallback
 * for tasks not yet in the store, expansion → full output reveal,
 * and the cancel button behavior.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { deferred } from "../test-support/deferred";

import { BgTaskChip } from "./BgTaskChip";
import { useSessionStore, type BgTask } from "../stores/sessionStore";
import { handleWsMessage } from "../hooks/useWebSocket";
import { loadBgTaskSnapshot } from "../lib/hydrateSession";

function makeTask(overrides: Partial<BgTask> = {}): BgTask {
  return {
    id: "t1",
    session_id: "s1",
    command: "yes | head -c 100",
    description: "fill buffer",
    status: "running",
    exit_code: null,
    output_preview: "",
    has_output: false,
    preview_truncated: false,
    truncated: false,
    started_at: "2026-05-18T00:00:00Z",
    completed_at: null,
    ...overrides,
  };
}

const saved = (task: BgTask, fields?: { stdout?: string; stderr?: string; command?: string }) =>
  ({ ...task, stdout: "", stderr: "", ...fields });

beforeEach(() => {
  useSessionStore.setState(useSessionStore.getInitialState(), true);
  useSessionStore.setState({ token: "tok", bgTasks: {} });
});

afterEach(() => {
  cleanup();
  useSessionStore.setState({ bgTasks: {} });
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("BgTaskChip", () => {
  it("keeps the summary failure reason and a single view-owned retry before any row is cached", async () => {
    const held = deferred<Response>();
    const fetcher = vi.fn().mockResolvedValueOnce(Response.json({ detail: "Summary unavailable" }, { status: 503 }))
      .mockReturnValueOnce(held.promise);
    vi.stubGlobal("fetch", fetcher);
    const view = render(<BgTaskChip sessionId="s1" taskId="t1" />);
    expect(await screen.findByRole("alert")).toHaveTextContent("HTTP 503). Summary unavailable");
    const details = screen.getByRole("button", { name: /Could not read summary/, expanded: false });
    fireEvent.click(details);
    expect(details).toHaveAttribute("aria-expanded", "true");
    expect(fetcher).toHaveBeenCalledTimes(1);
    const retry = screen.getByRole("button", { name: "Retry task summary" });
    fireEvent.click(retry);
    expect(retry).toBeDisabled();
    view.unmount();
    expect(fetcher.mock.calls[1][1].signal.aborted).toBe(true);
    await act(async () => held.resolve(Response.json(makeTask())));
    expect(useSessionStore.getState().bgTasks.s1).toBeUndefined();
  });
  it("uses summaries for 200 folded cards and a miss outside the list window", async () => {
    const sessionPath = "/api/sessions/s1";
    const summary = { ...makeTask({ status: "completed" }), output_preview: "preview", has_output: true, preview_truncated: true };
    const ids = Array.from({ length: 200 }, (_, index) => `recent-${index}`);
    const fetcher = vi.fn(async (url: string) => {
      const path = new URL(url).pathname;
      if (path === `${sessionPath}/bg-task-summaries`) {
        return Response.json(ids.map((id) => ({ ...summary, id })));
      }
      if (path === `${sessionPath}/bg-task-summaries/t1`) return Response.json(summary);
      return Response.json({}, { status: 404 });
    });
    vi.stubGlobal("fetch", fetcher);
    await act(async () => loadBgTaskSnapshot("s1"));
    const cards = render(<>{[...ids, "t1"].map((id) => <BgTaskChip key={id} sessionId="s1" taskId={id} />)}</>);
    await waitFor(() => expect(cards.container.querySelectorAll('button[aria-label="Expand bg task"]')).toHaveLength(201));
    expect(fetcher.mock.calls.map(([url]) => new URL(url).pathname)).toEqual([
      `${sessionPath}/bg-task-summaries`, `${sessionPath}/bg-task-summaries/t1`,
    ]);
  });

  it.each(["mounted", "mounted later", "hidden"] as const)("refreshes an omitted terminal card and active tasks without reading cached history (%s)", async (view) => {
    const current = makeTask({ status: "completed", delivery_disposition: "unknown", delivery_error: "Old return diagnosis" });
    const history = Array.from({ length: 450 }, (_, index) => ({ ...current, id: `history-${index}` }));
    const active = makeTask({ id: "active" });
    useSessionStore.getState().setActiveSessionId("s1");
    useSessionStore.getState().setBgTasks("s1", [...history, current, active]);
    const fetcher = vi.fn(async (url: string) => {
      const id = new URL(url).pathname.split("/").at(-1);
      if (id === "bg-task-summaries") return Response.json(history.slice(0, 200));
      return Response.json({ ...current, id, delivery_disposition: null, delivery_error: null });
    });
    vi.stubGlobal("fetch", fetcher);
    const card = () => render(<BgTaskChip sessionId="s1" taskId="t1" />);
    if (view !== "mounted later") {
      card();
      expect(screen.getByText("Old return diagnosis")).toBeInTheDocument();
    }
    if (view === "hidden") act(() => useSessionStore.getState().openAgentForm("agent"));
    await act(async () => loadBgTaskSnapshot("s1"));
    if (view === "mounted later") {
      expect(fetcher).toHaveBeenCalledTimes(2);
      card();
    }
    if (view === "hidden") {
      expect(fetcher).toHaveBeenCalledTimes(2);
      expect(screen.getByText("Old return diagnosis")).toBeInTheDocument();
      await act(async () => { useSessionStore.getState().showChat(); });
    }
    await waitFor(() => expect(screen.queryByText("Old return diagnosis")).toBeNull());
    const paths = fetcher.mock.calls.map(([url]) => new URL(url).pathname.split("/").at(-1));
    expect(paths).toEqual(["bg-task-summaries", "active", "t1"]);
  });

  it("retains confirmed terminal output after a failed refresh and through a virtual row remount", async () => {
    const task = makeTask({ status: "completed" });
    useSessionStore.setState({ activeSessionId: "s1" });
    useSessionStore.getState().upsertBgTask("s1", task);
    const fetcher = vi.fn(async () => Response.json(saved(task, { stdout: "Original terminal body" })))
      .mockResolvedValueOnce(Response.json(saved(task, { stdout: "Original terminal body" })))
      .mockResolvedValueOnce(new Response(null, { status: 503 }));
    vi.stubGlobal("fetch", fetcher);
    const renderCard = () => render(<BgTaskChip sessionId="s1" taskId="t1" />);
    const card = renderCard();
    const open = () => act(() => screen.getByRole("button", { name: "Expand bg task" }).click());
    open();
    expect(await screen.findByText("Original terminal body")).toBeVisible();
    act(() => screen.getByRole("button", { name: "Refresh output" }).click());
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load saved output");
    expect(screen.getByText("Original terminal body")).toBeVisible();
    card.unmount();
    const remounted = renderCard();
    open();
    expect(screen.getByText("Original terminal body")).toBeVisible();
    expect(fetcher).toHaveBeenCalledTimes(2);
    remounted.unmount();
    act(() => {
      useSessionStore.setState({ activeSessionId: "other" });
      useSessionStore.setState({ activeSessionId: "s1" });
    });
    renderCard();
    open();
    expect(fetcher).toHaveBeenCalledTimes(3);
    expect(await screen.findByText("Original terminal body")).toBeVisible();
  });

  it.each([true, false])("withdraws the card without retiring an independent event read (%s)", async (event) => {
    const summary = makeTask({ status: "completed" });
    let finishFirst!: (response: Response) => void;
    let firstSignal: AbortSignal | null | undefined;
    const fetcher = vi.fn(async () => Response.json(summary)).mockImplementationOnce((_url?: string, init?: RequestInit) => {
      firstSignal = init?.signal;
      return new Promise((resolve) => { finishFirst = resolve; });
    });
    vi.stubGlobal("fetch", fetcher);
    const card = render(<BgTaskChip sessionId="s1" taskId="t1" />);
    if (event) act(() => handleWsMessage({
      type: "bg_completed", session_id: "s1", task_id: "t1", status: "completed", completed_at: "done",
    }));
    card.unmount();
    expect(firstSignal?.aborted).toBe(!event);
    await act(async () => finishFirst(Response.json(summary)));
    expect(useSessionStore.getState().bgTasks.s1?.[0].status).toBe(event ? "completed" : undefined);
  });

  it("cancels a saved output refresh when a retained chat is left and revisited in one commit", async () => {
    const task = makeTask({ status: "completed", delivery_disposition: "unknown", delivery_error: "Original diagnosis" });
    useSessionStore.setState({ activeSessionId: "s1" });
    useSessionStore.getState().upsertBgTask("s1", task);
    let finishRefresh!: (response: Response) => void;
    let signal: AbortSignal | null | undefined;
    const fetcher = vi.fn(async (_url: string, init?: RequestInit) => {
      signal = init?.signal;
      return new Promise<Response>((resolve) => { finishRefresh = resolve; });
    }).mockResolvedValueOnce(Response.json(saved(task, { stdout: "Confirmed output" })));
    vi.stubGlobal("fetch", fetcher);
    const card = render(<BgTaskChip sessionId="s1" taskId="t1" />);
    act(() => screen.getByRole("button", { name: "Expand bg task" }).click());
    expect(await screen.findByText("Confirmed output")).toBeVisible();
    act(() => screen.getByRole("button", { name: "Refresh output" }).click());
    act(() => {
      useSessionStore.setState({ mainView: "schedules" });
      useSessionStore.setState({ mainView: "chat" });
    });
    expect(signal?.aborted).toBe(true);
    await act(async () => finishRefresh(Response.json(saved({
      ...task, delivery_error: "Obsolete diagnostic",
    }, { stdout: "Obsolete output" }))));
    expect(screen.getByText("Confirmed output")).toBeVisible();
    expect(screen.queryByText("Obsolete output")).toBeNull();
    expect(useSessionStore.getState().bgTasks.s1[0].delivery_error).toBe("Original diagnosis");
    expect(fetcher).toHaveBeenCalledTimes(2);
    card.unmount();
    fetcher.mockResolvedValueOnce(Response.json(saved(task, { stdout: "Fresh output" })));
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    act(() => screen.getByRole("button", { name: "Expand bg task" }).click());
    expect(await screen.findByText("Fresh output")).toBeVisible();
    expect(fetcher).toHaveBeenCalledTimes(3);
  });

  it("reads saved output only on expansion or explicit refresh even after a reconnect", async () => {
    const summary = makeTask({ status: "completed", output_preview: "😀".repeat(100), has_output: true });
    const diagnostic = "x".repeat(160) + "Original unabridged explanation";
    const detail = { ...saved(summary), delivery_disposition: "unknown", delivery_error: diagnostic };
    useSessionStore.setState({ connected: true });
    useSessionStore.getState().upsertBgTask("s1", summary);
    const fetcher = vi.fn(async () => Response.json(detail)).mockResolvedValueOnce(new Response(null, { status: 503 }));
    vi.stubGlobal("fetch", fetcher);
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    expect(screen.getByText(summary.output_preview!)).toHaveAttribute("title", summary.output_preview);
    expect(screen.queryByText("Preview truncated")).toBeNull();
    act(() => screen.getByRole("button", { name: "Expand bg task" }).click());
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load saved output");
    act(() => useSessionStore.setState({ connected: false }));
    act(() => useSessionStore.setState({ connected: true }));
    expect(fetcher).toHaveBeenCalledTimes(1);
    act(() => screen.getByRole("button", { name: "Refresh output" }).click());
    const disclosure = await screen.findByText("Return diagnostic from the saved read");
    act(() => disclosure.click());
    expect(screen.getByText(diagnostic)).toBeVisible();
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it("shows a cancellation conflict without overwriting execution or delivery", async () => {
    useSessionStore.getState().setBgTasks("s1", [makeTask({ delivery_disposition: "unknown", delivery_error: "Original return error" })]);
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ detail: "Task is retiring" }, { status: 409 })));
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    act(() => screen.getByRole("button", { name: /cancel/i }).click());
    expect(await screen.findByRole("alert")).toHaveTextContent("Task is retiring");
    expect(useSessionStore.getState().bgTasks.s1[0]).toMatchObject({ status: "running", delivery_error: "Original return error" });
  });

  it.each(["unknown", null] as const)("keeps newer HTTP list delivery (%s) while an old detail fills output", async (disposition) => {
    const old = makeTask({ status: "completed", exit_code: 0,
      delivery_disposition: "stopped", delivery_error: "Old delivery" });
    let detailResponse!: (response: Response) => void;
    let listResponse!: (response: Response) => void;
    vi.stubGlobal("fetch", vi.fn()
      .mockImplementationOnce(() => new Promise<Response>((resolve) => { detailResponse = resolve; }))
      .mockImplementationOnce(() => new Promise<Response>((resolve) => { listResponse = resolve; })));
    useSessionStore.getState().upsertBgTask("s1", old);
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    await act(async () => screen.getByRole("button", { expanded: false }).click());
    const list = loadBgTaskSnapshot("s1");
    await act(async () => {
      listResponse(Response.json([{ ...old, delivery_disposition: disposition,
        delivery_error: disposition ? "New delivery" : null }]));
      await list;
    });
    await act(async () => detailResponse(Response.json(saved(old, { stdout: "Full HTTP detail" }))));
    expect(screen.getByText("Full HTTP detail")).toBeInTheDocument();
    expect(screen.queryByText("Old delivery")).toBeNull();
    if (disposition) expect(screen.getByText("New delivery")).toBeInTheDocument();
    expect(useSessionStore.getState().bgTasks.s1[0]).toMatchObject({
      status: "completed", delivery_disposition: disposition, delivery_error: disposition ? "New delivery" : null,
    });
  });

  it("keeps completed WS facts while a late running detail supplies output", async () => {
    let respond!: (response: Response) => void;
    vi.stubGlobal("fetch", vi.fn((url: string) => url.includes("/bg-tasks/")
      ? new Promise<Response>((resolve) => { respond = resolve; })
      : Promise.resolve(Response.json(makeTask({ status: "completed", truncated: true, exit_code: 0, completed_at: "finished" })))));
    useSessionStore.getState().upsertBgTask("s1", makeTask());
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    await act(async () => screen.getByRole("button", { expanded: false }).click());
    act(() => {
      handleWsMessage({ type: "bg_completed", session_id: "s1", task_id: "t1",
        status: "completed", exit_code: 0, completed_at: "finished", truncated: true });
      handleWsMessage({ type: "bg_delivery", session_id: "s1", task_id: "t1",
        delivery_disposition: "unknown", delivery_error: "Later delivery error" });
    });
    await act(async () => respond(Response.json(saved(makeTask(), { stdout: "Full original output" }))));
    expect(screen.getByText("bg · completed")).toBeInTheDocument();
    expect(screen.getByText("Full original output")).toBeInTheDocument();
    expect(screen.getByText("Later delivery error")).toBeInTheDocument();
    expect(useSessionStore.getState().bgTasks.s1[0]).toMatchObject({
      status: "completed", exit_code: 0, completed_at: "finished", truncated: true,
    });
    act(() => screen.getByRole("button", { name: "Collapse bg task" }).click());
    act(() => screen.getByRole("button", { name: "Expand bg task" }).click());
    expect(screen.getByRole("status")).toHaveTextContent("Loading saved output");
    await act(async () => respond(Response.json(saved(makeTask({
      status: "completed", completed_at: "finished", exit_code: 0, truncated: true,
    })))));
    expect(screen.getByText("No saved output")).toBeInTheDocument();
    const beforeReopen = vi.mocked(fetch).mock.calls.length;
    act(() => screen.getByRole("button", { name: "Collapse bg task" }).click());
    act(() => screen.getByRole("button", { name: "Expand bg task" }).click());
    expect(vi.mocked(fetch)).toHaveBeenCalledTimes(beforeReopen);
    expect(screen.getByText("No saved output")).toBeInTheDocument();
  });

  it.each(["unmount", "account", "service", "connection", "selection"] as const)("discards details after %s invalidates the observation", async (boundary) => {
    let respond!: (response: Response) => void;
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => { respond = resolve; })));
    const view = render(<BgTaskChip sessionId="s1" taskId="t1" />);
    const original = respond;
    const signal = vi.mocked(fetch).mock.calls[0][1]!.signal!;
    act(() => {
      if (boundary === "unmount") view.unmount();
      else if (boundary === "account") useSessionStore.setState({ accountGeneration: 22 });
      else if (boundary === "connection") useSessionStore.setState({ connected: true });
      else if (boundary === "selection") useSessionStore.setState({ activeSessionId: "s2" });
      else useSessionStore.setState({ dispatchGeneration: "replacement" });
      expect(signal.aborted).toBe(true);
    });
    await act(async () => original(Response.json(makeTask({ status: "completed", output_preview: "obsolete" }))));
    expect(useSessionStore.getState().bgTasks.s1).toBeUndefined();
  });

  it.each([200, 503])("withdraws a card-only summary before a late HTTP %s on leaving chat", async (status) => {
    useSessionStore.setState({ activeSessionId: "s1" });
    const old = deferred<Response>();
    const fetcher = vi.fn().mockReturnValueOnce(old.promise)
      .mockResolvedValueOnce(Response.json(makeTask({ output_preview: "Current" })));
    vi.stubGlobal("fetch", fetcher);
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    act(() => useSessionStore.getState().openManage("monitor"));
    expect(fetcher.mock.calls[0][1].signal.aborted).toBe(true);
    await act(async () => old.resolve(status === 200 ? Response.json(makeTask()) : new Response(null, { status })));
    expect(useSessionStore.getState().bgTasks.s1).toBeUndefined();
    expect(useSessionStore.getState().bgTaskReadFailures.s1).toBeUndefined();
    await act(async () => useSessionStore.getState().showChat());
    expect(screen.getByText("Current")).toBeVisible();
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it("keeps the completion event's shared read and subsequent confirmation when leaving chat", async () => {
    useSessionStore.setState({ activeSessionId: "s1" });
    const shared = deferred<Response>();
    const fetcher = vi.fn().mockReturnValueOnce(shared.promise)
      .mockResolvedValueOnce(Response.json(makeTask({ status: "completed", output_preview: "From event" })));
    vi.stubGlobal("fetch", fetcher);
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    act(() => {
      handleWsMessage({ type: "bg_completed", session_id: "s1", task_id: "t1", status: "completed", exit_code: 0, completed_at: "now" });
      useSessionStore.getState().openManage("monitor");
    });
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect(fetcher.mock.calls[0][1].signal.aborted).toBe(false);
    await act(async () => shared.resolve(Response.json(makeTask())));
    expect(fetcher).toHaveBeenCalledTimes(2);
    expect(useSessionStore.getState().bgTasks.s1[0]).toMatchObject({ status: "completed", output_preview: "From event" });
  });

  it("accepts newer detail diagnostics after an old list inserted the task", async () => {
    const old = makeTask({ status: "completed", exit_code: 0, delivery_disposition: null, delivery_error: null });
    let respond!: (response: Response) => void;
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((resolve) => { respond = resolve; })));
    const baseline = useSessionStore.getState().bgTasks.s1 ?? [];
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    act(() => {
      handleWsMessage({ type: "bg_delivery", session_id: "s1", task_id: "t1",
        delivery_disposition: "unknown", delivery_error: "New reason" });
      useSessionStore.getState().setBgTasks("s1", [old], baseline);
    });
    await act(async () => respond(new Response(JSON.stringify({ ...old,
      delivery_disposition: "unknown", delivery_error: "New reason", output_preview: "Fetched preview" }), { status: 200 })));
    await waitFor(() => expect(screen.getByText("Fetched preview")).toBeInTheDocument());
    expect(screen.getByText("Return admission unconfirmed")).toBeInTheDocument();
    expect(screen.getByText("New reason")).toBeInTheDocument();
  });

  it.each([
    ["mount", null, "unknown"],
    ["mount", "unknown", null],
    ["expanded", null, "stopped"],
    ["expanded", "unknown", null],
  ] as const)("preserves delivery events across a late %s detail response (%s → %s)", async (entry, oldDisposition, disposition) => {
    const old = makeTask({ status: "completed", exit_code: 0,
      delivery_disposition: oldDisposition, delivery_error: oldDisposition ? "Old reason" : null });
    let respond!: (response: Response) => void;
    const fetchMock = vi.fn(() => new Promise<Response>((resolve) => { respond = resolve; }));
    vi.stubGlobal("fetch", fetchMock);
    if (entry === "expanded") useSessionStore.getState().upsertBgTask("s1", old);
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    if (entry === "expanded") {
      await act(async () => screen.getByRole("button", { expanded: false }).click());
    }
    expect(fetchMock).toHaveBeenCalledTimes(1);
    act(() => {
      if (entry === "mount") useSessionStore.getState().upsertBgTask("s1", old);
      handleWsMessage({ type: "bg_delivery", session_id: "s1", task_id: "t1",
        delivery_disposition: disposition, delivery_error: disposition ? "New reason" : null });
    });
    const body = entry === "expanded" ? saved(old, { stdout: "Fetched output" }) :
      { ...old, output_preview: "Fetched output" };
    await act(async () => respond(Response.json(body)));
    await waitFor(() => expect(screen.getByText("Fetched output")).toBeInTheDocument());
    if (disposition) {
      expect(screen.getByText(disposition === "unknown" ? "Return admission unconfirmed" : "Automatic return stopped")).toBeInTheDocument();
      expect(screen.getByText("New reason")).toBeInTheDocument();
    } else {
      expect(screen.queryByText("Return admission unconfirmed")).toBeNull();
    }
    expect(screen.queryByText("Old reason")).toBeNull();
  });

  it.each([
    ["unknown", "Return admission unconfirmed"],
    ["stopped", "Automatic return stopped"],
  ] as const)("keeps command success separate from %s return admission", (disposition, label) => {
    useSessionStore.getState().upsertBgTask("s1", makeTask({ status: "completed", exit_code: 0 }));
    handleWsMessage({
      type: "bg_delivery", session_id: "s1", task_id: "t1",
      delivery_disposition: disposition, delivery_error: "Original return reason",
    });
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    expect(screen.getByText("bg · completed")).toBeInTheDocument();
    expect(screen.getByText(label)).toBeInTheDocument();
    expect(screen.getByText("Original return reason")).toBeInTheDocument();
    act(() => handleWsMessage({
      type: "bg_delivery", session_id: "s1", task_id: "t1",
      delivery_disposition: null, delivery_error: null,
    }));
    expect(screen.queryByText(label)).toBeNull();
    expect(screen.getByText("bg · completed")).toBeInTheDocument();
  });

  it("shows the live task limits and the actual timeout reason", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("", { status: 404 })));
    handleWsMessage({
      type: "bg_started", session_id: "s1", task_id: "t1", command: "sleep 10",
      description: "quiet phase", started_at: "2026-10-13T00:00:00Z",
      idle_timeout_seconds: 60, timeout_seconds: 1800,
    });
    handleWsMessage({
      type: "bg_completed", session_id: "s1", task_id: "t1", status: "failed",
      exit_code: -15, stop_reason: "idle_timeout", idle_timeout_seconds: 60,
      timeout_seconds: 1800, completed_at: "2026-10-13T00:01:01Z",
    });
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    expect(screen.getByText("Stopped after 60s without output")).toBeInTheDocument();
    await act(async () => screen.getByRole("button", { expanded: false }).click());
    expect(screen.getByText("Idle timeout: 60s · Total timeout: 1800s")).toBeInTheDocument();
  });

  it.each([
    [0, 2, "Idle timeout: disabled · Total timeout: 2s"],
    [null, null, "Idle timeout: unknown · Total timeout: unknown"],
  ] as const)("reads limits from task details without inventing missing history", async (idle, total, label) => {
    const task = makeTask({ status: "failed", exit_code: -15,
      idle_timeout_seconds: idle, timeout_seconds: total, stop_reason: null });
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(task), { status: 200 })));
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    await waitFor(() => expect(screen.getByText(/bg · failed/i)).toBeInTheDocument());
    await act(async () => screen.getByRole("button", { expanded: false }).click());
    expect(screen.getByText(label)).toBeInTheDocument();
    expect(screen.getByText("Stop reason not recorded")).toBeInTheDocument();
  });

  it("shows a loading placeholder when the task isn't in the store yet", () => {
    // fetch will return null (404-ish); chip stays in placeholder state.
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response("not found", { status: 404 })
      )
    );
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    expect(screen.getByText(/loading bg task/i)).toBeInTheDocument();
  });

  it.each([null, "Use password abc123", "echo first && echo second", "curl -u demo:abc123 https://example.test/",
    "https://demo:abc123@example.test/"])("does not expose unsafe launch text (%s)", description => {
    const task = makeTask({ description, command: "echo password abc123\necho second" });
    vi.stubGlobal("fetch", vi.fn(async () => Response.json([task])));
    useSessionStore.getState().upsertBgTask("s1", task);
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    const title = screen.getByRole("button", { name: "Expand bg task" });
    expect(title).toHaveTextContent("bg · running");
    expect(title).not.toHaveTextContent(/abc123|second/);
    expect(title.querySelector("[title]")).toBeNull();
  });

  it("renders the running state with description + cancel button", () => {
    // Stub fetch to return an empty JSON object — the chip's mount-time
    // refetch shouldn't crash the test; we already pre-seeded the store.
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 200 }))
    );
    useSessionStore.getState().upsertBgTask("s1", makeTask());
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    expect(screen.getByText(/bg · running/i)).toBeInTheDocument();
    expect(screen.getByText("fill buffer")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /cancel/i })
    ).toBeInTheDocument();
  });

  it("renders the completed state without a cancel button", () => {
    // Stub fetch to return an empty JSON object — the chip's mount-time
    // refetch shouldn't crash the test; we already pre-seeded the store.
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 200 }))
    );
    useSessionStore.getState().upsertBgTask(
      "s1",
      makeTask({ status: "completed", exit_code: 0 })
    );
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    expect(screen.getByText(/bg · completed/i)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /cancel/i })).toBeNull();
  });

  it("shows an exit-code badge for failed tasks", () => {
    // Stub fetch to return an empty JSON object — the chip's mount-time
    // refetch shouldn't crash the test; we already pre-seeded the store.
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 200 }))
    );
    useSessionStore.getState().upsertBgTask(
      "s1",
      makeTask({ status: "failed", exit_code: 7 })
    );
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    expect(screen.getByText(/bg · failed/i)).toBeInTheDocument();
    expect(screen.getByText(/exit 7/i)).toBeInTheDocument();
  });

  it("expanding shows full stdout/stderr panes", async () => {
    const summary = makeTask({ status: "completed", exit_code: 0, output_preview: "line three", has_output: true, preview_truncated: true });
    const detail = saved(summary, { command: "complete saved command", stdout: "line one\nline two\nline three", stderr: "saved stderr" });
    const fetcher = vi.fn(async () => Response.json(detail));
    vi.stubGlobal("fetch", fetcher);
    useSessionStore.getState().upsertBgTask(
      "s1",
      summary
    );
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    // Last line is shown as the collapsed preview.
    expect(screen.getByText("line three")).toBeInTheDocument();
    // Expand.
    const trigger = screen.getByRole("button", { expanded: false });
    act(() => trigger.click());
    await waitFor(() =>
      expect(screen.getByRole("button", { expanded: true })).toBeInTheDocument()
    );
    expect(await screen.findByText(/line one/)).toBeInTheDocument();
    expect(screen.getByText("complete saved command")).toBeInTheDocument();
    expect(screen.getByText("saved stderr")).toBeInTheDocument();
    act(() => screen.getByRole("button", { name: "Collapse bg task" }).click());
    act(() => screen.getByRole("button", { name: "Expand bg task" }).click());
    expect(screen.getByText(/line one/)).toBeInTheDocument();
    expect(fetcher).toHaveBeenCalledTimes(1);
    act(() => screen.getByRole("button", { name: "Refresh output" }).click());
    expect(await screen.findByText("saved stderr")).toBeInTheDocument();
    expect(fetcher).toHaveBeenCalledTimes(2);
  });

  it("clicking cancel POSTs to the cancel endpoint", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      // The cancel POST is the URL we want to assert on.
      const url = typeof input === "string" ? input : input.toString();
      if (url.endsWith("/cancel") && init?.method === "POST") {
        return new Response(JSON.stringify({ cancelled: true, task_id: "t1" }), {
          status: 200,
          headers: { "content-type": "application/json" },
        });
      }
      // Any other fetch (the initial chip metadata refetch) is a no-op.
      return new Response("{}", { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);
    useSessionStore.getState().upsertBgTask("s1", makeTask());
    render(<BgTaskChip sessionId="s1" taskId="t1" />);

    const cancelBtn = screen.getByRole("button", { name: /cancel/i });
    act(() => cancelBtn.click());

    await waitFor(() => {
      const cancelCall = fetchMock.mock.calls.find((args) => {
        const [url, init] = args as [
          RequestInfo | URL,
          RequestInit | undefined,
        ];
        return (
          typeof url === "string" &&
          url.includes("/bg-tasks/t1/cancel") &&
          init?.method === "POST"
        );
      });
      expect(cancelCall).toBeDefined();
    });
  });

  it("fetches the task on mount when it isn't already in the store", async () => {
    const fetched: BgTask = makeTask({ status: "completed", exit_code: 0 });
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(JSON.stringify(fetched), {
          status: 200,
          headers: { "content-type": "application/json" },
        })
      )
    );
    render(<BgTaskChip sessionId="s1" taskId="t1" />);
    await waitFor(() =>
      expect(screen.getByText(/bg · completed/i)).toBeInTheDocument()
    );
  });
});
