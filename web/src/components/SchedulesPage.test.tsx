import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { SchedulesPage } from "./SchedulesPage";
import { SidebarManage } from "./SidebarManage";
import { handleWsMessage } from "../hooks/useWebSocket";
import { useSessionStore, type Schedule } from "../stores/sessionStore";

const schedule = (o: Partial<Schedule> = {}): Schedule =>
  ({
    id: "sch1",
    agent_id: "ag1",
    name: "Daily digest",
    prompt: "summarize the inbox",
    interval_seconds: null,
    cron: "18 7 * * *",
    timezone: "America/Los_Angeles",
    recurrence_label: "Every day at 7:18 AM",
    enabled: true,
    created_at: "2026-01-01T00:00:00Z",
    origin_session_id: null,
    run_at: null,
    next_run_at: null,
    last_run_session_id: null,
    ...o,
  }) as Schedule;

function mount(schedules: Schedule[]) {
  useSessionStore.setState({
    token: "tok",
    schedules,
    agents: [
      { id: "ag1", name: "Octo", avatar: "🐙" } as unknown as ReturnType<
        typeof useSessionStore.getState
      >["agents"][number],
    ],
    sessions: [],
    activeSessionId: null,
  });
  return render(<SchedulesPage onToggleSidebar={() => {}} />);
}

beforeEach(() => {
  useSessionStore.setState({ token: "tok", accountGeneration: useSessionStore.getState().accountGeneration + 1 });
  vi.stubGlobal(
    "fetch",
    vi.fn(
      async () =>
        new Response("[]", {
          status: 200,
          headers: { "Content-Type": "application/json" },
        })
    )
  );
});

afterEach(() => {
  cleanup();
  useSessionStore.getState().setToken("");
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

describe("Schedule summaries", () => {
  it("identifies a paused timing error and keeps the entire expression visible", async () => {
    const bad = schedule({ enabled: false, invalid_reason: "invalid_recurrence: empty weekday",
      cron: "0 9 * * 1,,3", recurrence_label: "Cron 0 9 * * 1,,3" });
    vi.mocked(fetch).mockImplementation(async () => Response.json([bad]));
    mount([bad]);
    expect(screen.getByRole("alert").textContent).toContain("invalid timing");
    expect(screen.getAllByText(/0 9 \* \* 1,,3/)).toHaveLength(1);
  });

  it("refreshes the configured conversation after archive without guessing the successor", async () => {
    let anchored = schedule({ origin_session_id: "original", next_run_at: "2030-01-01T18:00:00Z" });
    const separate = schedule({ id: "separate" });
    vi.mocked(fetch).mockImplementation(async (url) =>
      Response.json(String(url).endsWith("/api/schedules") ? [anchored, separate] : []));
    mount([]);
    expect(await screen.findByText(/Conversation original when live/)).toBeTruthy();
    expect(screen.getByText("Separate session per run")).toBeTruthy();
    expect(screen.getByText(/local time/)).toBeTruthy();
    anchored = { ...anchored, origin_session_id: "actual" };
    act(() => handleWsMessage({ type: "session_archived", old_session_id: "original", new_session_id: "proposed" }));
    expect(await screen.findByText(/Conversation actual when live/)).toBeTruthy();
    expect(screen.queryByText(/Conversation proposed/)).toBeNull();
  });

  const ineligible = [
    schedule({ id: "disabled", enabled: false, next_run_at: "2026-03-10T04:00:00Z" }),
    schedule({ id: "missing" }),
    schedule({ id: "invalid", next_run_at: "invalid time" }),
  ];

  it.each([
    {
      name: "choose the earliest instant across offsets",
      rows: [
        ...ineligible,
        schedule({ id: "later", next_run_at: "2026-03-10T05:00:00-02:00" }),
        schedule({ id: "earlier", next_run_at: "2026-03-10T14:00:00+08:00" }),
      ],
      next: new Date("2026-03-10T06:00:00Z"),
    },
    { name: "omit the next time when no schedule qualifies", rows: ineligible, next: null },
  ])("the page and sidebar $name", async ({ rows, next }) => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-03-08T00:00:00Z"));
    vi.mocked(fetch).mockImplementation(async (url) =>
      Response.json(String(url).endsWith("/api/schedules") ? rows : [])
    );
    render(<><SidebarManage /><SchedulesPage onToggleSidebar={() => {}} /></>);

    const count = rows.length;
    const heading = await screen.findByText(new RegExp(`^${count} schedules`));
    const sidebar = screen.getByRole("button", { name: /^Schedules/ });
    const label = next
      ? ` · next ${next.toLocaleDateString([], { weekday: "short" })} ${next.toLocaleTimeString([], {
        hour: "2-digit", minute: "2-digit", hour12: false,
      })} local`
      : "";
    expect(heading.textContent).toBe(`${count} schedules${label}`);
    expect(sidebar.textContent).toBe(`Schedules${count}${label}`);
  });
});

describe("SchedulesPage run history", () => {
  it("shows the legacy trigger time and unverified session without claiming a completion", async () => {
    const current = schedule({
      last_fired_at: "2026-01-02T07:00:00Z",
      last_run_session_id: "session-from-a-different-fire",
      last_run_session_available: true,
      last_run_outcome: "legacy/unknown",
    });
    vi.mocked(fetch).mockImplementation(async (url) =>
      Response.json(String(url).endsWith("/api/schedules") ? [current] : []));
    mount([current]);
    await waitFor(() => expect(useSessionStore.getState().scheduleRead.loaded).toBe(true));
    fireEvent.click(screen.getByText("Daily digest"));

    const history = within(screen.getByRole("region", { name: "Legacy history" }));
    expect(history.getByText("Recorded trigger time")).toBeTruthy();
    expect(history.getByText("Outcome unknown")).toBeTruthy();
    expect(history.getByRole("button", { name: "Open unverified session" })).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Last completed" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Cancel fire" })).toBeNull();
  });

  it("refreshes an open card as an active fire becomes the last completed fire", async () => {
    let current = schedule({
      last_completed_fire_id: "fire-1",
      last_fired_at: "2026-01-02T07:00:00Z",
      last_completed_at: "2026-01-02T07:20:00Z",
      last_run_outcome: "success",
      last_run_session_id: "sess-older",
    });
    vi.mocked(fetch).mockImplementation(async (url) =>
      Response.json(String(url).endsWith("/api/schedules") ? [current] : []));
    mount([current]);
    await waitFor(() => expect(useSessionStore.getState().scheduleRead.loaded).toBe(true));
    fireEvent.click(screen.getByText("Daily digest"));

    expect(screen.queryByLabelText("Active fire")).toBeNull();
    current = { ...current, active_fire_id: "fire-2", active_request_id: "req-2",
      active_fired_at: "2026-01-03T08:00:00Z", active_session_id: "sess-current" };
    act(() => handleWsMessage({ type: "schedules_changed" }));
    const active = await screen.findByLabelText("Active fire");
    const completed = screen.getByLabelText("Last completed");
    expect(active.querySelector("time")?.dateTime).toBe(current.active_fired_at);
    expect(Array.from(completed.querySelectorAll("time"), (time) => time.dateTime))
      .toEqual([current.last_fired_at, current.last_completed_at]);
    expect(within(completed).getByText("Succeeded")).toBeTruthy();

    fireEvent.click(within(active).getByRole("button", { name: "Open active fire session" }));
    expect(useSessionStore.getState().activeSessionId).toBe("sess-current");
    fireEvent.click(within(completed).getByRole("button", { name: "Open last completed session" }));
    expect(useSessionStore.getState().activeSessionId).toBe("sess-older");

    current = { ...current, active_fire_id: null, active_request_id: null, active_session_id: null,
      active_fired_at: null, last_completed_fire_id: "fire-2", last_fired_at: "2026-01-03T08:00:00Z",
      last_completed_at: "2026-01-03T08:22:00Z", last_run_outcome: "failed", last_run_session_id: "sess-current" };
    act(() => handleWsMessage({ type: "schedules_changed" }));
    await within(completed).findByText("Failed");
    expect(screen.queryByLabelText("Active fire")).toBeNull();
    expect(Array.from(completed.querySelectorAll("time"), (time) => time.dateTime))
      .toEqual([current.last_fired_at, current.last_completed_at]);
    fireEvent.click(within(completed).getByRole("button", { name: "Open last completed session" }));
    expect(useSessionStore.getState().activeSessionId).toBe("sess-current");
  });

  it("shows an unverified legacy result without a session link", async () => {
    const current = schedule({ last_fired_at: "2026-01-01T07:00:00Z", last_run_outcome: "legacy/unknown" });
    vi.mocked(fetch).mockImplementation(async (url) =>
      Response.json(String(url).endsWith("/api/schedules") ? [current] : []));
    mount([current]);
    await waitFor(() => expect(useSessionStore.getState().scheduleRead.loaded).toBe(true));
    fireEvent.click(screen.getByText("Daily digest"));
    const previous = screen.getByLabelText("Legacy history");
    expect(within(previous).queryByRole("button")).toBeNull();
    expect(within(previous).getByText("Outcome unknown")).toBeTruthy();
  });

  it.each([204, 409])("refreshes the active card after cancellation returns %s", async (status) => {
    const original = schedule({
      active_fire_id: "clicked-fire", active_request_id: "clicked-request", active_session_id: "original-session",
      active_fired_at: "2026-01-03T08:00:00Z",
    });
    const cancelledAt = "2026-01-03T08:22:00Z";
    let stored = original;
    const post = vi.fn();
    vi.mocked(fetch).mockImplementation(async (url, init) => {
      if (init?.method !== "POST") return Response.json([stored]);
      post(new URL(String(url)).pathname, JSON.parse(String(init.body)), new Headers(init.headers).get("Authorization"));
      if (status === 409) {
        stored = { ...original, active_fire_id: "next-fire", active_request_id: "next-request",
          active_session_id: "next-session", active_fired_at: "2026-01-03T09:00:00Z" };
        return Response.json({ detail: "This fire is no longer active." }, { status });
      }
      stored = { ...original, active_fire_id: null, active_request_id: null, active_session_id: null,
        last_completed_fire_id: original.active_fire_id, last_fired_at: original.active_fired_at,
        last_completed_at: cancelledAt, last_run_outcome: "cancelled_before_start",
        last_run_session_id: original.active_session_id, last_run_session_available: true };
      return new Response(null, { status });
    });
    mount([original]);
    await waitFor(() => expect(useSessionStore.getState().scheduleRead.loaded).toBe(true));
    fireEvent.click(screen.getByText("Daily digest"));
    fireEvent.click(within(screen.getByLabelText("Active fire")).getByRole("button", { name: "Cancel fire" }));
    expect(post).toHaveBeenCalledExactlyOnceWith("/api/schedules/sch1/active-fire/cancel", {
      fire_id: "clicked-fire", request_id: "clicked-request",
    }, "Bearer tok");

    if (status === 409) {
      expect((await screen.findByRole("alert")).textContent).toBe("This fire is no longer active.");
      await waitFor(() => expect(screen.getByLabelText("Active fire").querySelector("time")?.dateTime)
        .toBe("2026-01-03T09:00:00Z"));
      fireEvent.click(within(screen.getByLabelText("Active fire")).getByRole("button", { name: "Open active fire session" }));
      expect(useSessionStore.getState().activeSessionId).toBe("next-session");
    } else {
      const completed = await screen.findByLabelText("Last completed");
      expect(within(completed).getByText("Cancelled before starting")).toBeTruthy();
      expect(Array.from(completed.querySelectorAll("time"), (time) => time.dateTime))
        .toEqual([original.active_fired_at, cancelledAt]);
      expect(screen.queryByLabelText("Active fire")).toBeNull();
      expect(screen.queryByRole("alert")).toBeNull();
      fireEvent.click(within(completed).getByRole("button", { name: "Open last completed session" }));
      expect(useSessionStore.getState().activeSessionId).toBe("original-session");
    }
  });

  it("shows a cancelled fire with unknown time and an unavailable conversation", async () => {
    const row = schedule({
      last_completed_fire_id: "cancelled-fire", last_fired_at: "2026-01-03T08:00:00Z", last_completed_at: null,
      last_run_outcome: "cancelled_before_start", last_run_session_id: "deleted", last_run_session_available: false,
    });
    vi.mocked(fetch).mockImplementation(async () => Response.json([row]));
    mount([row]);
    await waitFor(() => expect(useSessionStore.getState().scheduleRead.loaded).toBe(true));
    fireEvent.click(screen.getByText("Daily digest"));
    const completed = within(screen.getByLabelText("Last completed"));
    expect(completed.getByText("Cancelled before starting")).toBeTruthy();
    expect(completed.getByText("Cancellation time unknown")).toBeTruthy();
    expect(completed.getByText("Session unavailable")).toBeTruthy();
    expect(completed.queryByRole("button")).toBeNull();
  });

  it("keeps the proven completion when a later fire is unknown and its session is gone", () => {
    mount([schedule({
      last_completed_fire_id: "fire-proven", last_run_outcome: "success", last_run_session_id: "deleted",
      last_run_session_available: false, last_completed_at: "2026-01-02T07:20:00Z",
      last_unknown_fire_id: "fire-unknown", last_unknown_fired_at: "2026-01-03T08:00:00Z",
      last_unknown_session_id: "unknown-session", last_unknown_session_available: true,
    })]);
    fireEvent.click(screen.getByText("Daily digest"));

    const completed = within(screen.getByLabelText("Last completed"));
    expect(completed.getByText("Succeeded")).toBeTruthy();
    expect(completed.getByText("Session unavailable")).toBeTruthy();
    expect(completed.queryByRole("button")).toBeNull();
    const unknown = within(screen.getByLabelText("Unconfirmed fire"));
    expect(unknown.getByText("Outcome unknown")).toBeTruthy();
    fireEvent.click(unknown.getByRole("button", { name: "Open unconfirmed fire session" }));
    expect(useSessionStore.getState().activeSessionId).toBe("unknown-session");
  });
});

describe("Schedule knowledge controls", () => {
  it("lets a human authorize a paused legacy task without enabling it", async () => {
    const old = schedule({ enabled: false, invalid_reason: "knowledge_contract_missing" });
    let stored = old;
    vi.mocked(fetch).mockImplementation(async (_url, init) => {
      if (init?.method === "PATCH") {
        expect(JSON.parse(String(init.body))).toEqual({ wiki_mode: "read" });
        stored = { ...old, wiki_mode: "read", invalid_reason: null };
        return Response.json(stored);
      }
      return Response.json([stored]);
    });
    mount([old]);
    await waitFor(() => expect(screen.getByRole("switch").hasAttribute("disabled")).toBe(true));
    fireEvent.change(screen.getByLabelText("Wiki maintenance for Daily digest"), { target: { value: "read" } });
    await waitFor(() => expect(screen.getByRole("switch").hasAttribute("disabled")).toBe(false));
    expect(screen.getByRole("switch").getAttribute("aria-checked")).toBe("false");
  });

  it("shows a rejected control change without applying it locally", async () => {
    const old = schedule({ wiki_mode: "read" });
    vi.mocked(fetch).mockImplementation(async (_url, init) =>
      init?.method === "PATCH"
        ? Response.json({ detail: "The original scope is unavailable" }, { status: 422 })
        : Response.json([old])
    );
    mount([old]);
    fireEvent.change(screen.getByLabelText("Wiki maintenance for Daily digest"), { target: { value: "auto" } });
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("The original scope is unavailable"));
    expect((screen.getByLabelText("Wiki maintenance for Daily digest") as HTMLSelectElement).value).toBe("read");
  });
});
