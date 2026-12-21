import { backendCatalogFixture } from "../test-support/backendCatalog";
/**
 * Renderer tests for the Agents sidebar section — specifically its fold state.
 *
 * The section used to unfold whichever agent it auto-selected on load, so
 * opening Octopus always spilled one agent's sessions into the sidebar before
 * you'd clicked anything. Every agent now starts folded on every load, and
 * unfolding is only ever something the user did.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { SidebarAgents } from "./SidebarAgents";
import { AgentFormPage } from "./AgentFormPage";
import { deferred } from "../test-support/deferred";
import { refreshAgents } from "../lib/refreshAgents";
import {
  useSessionStore,
  type Agent,
  type SessionInfo,
} from "../stores/sessionStore";

const agent = (o: Partial<Agent> = {}): Agent =>
  ({
    id: "ag1",
    name: "Octo",
    description: "",
    avatar: "🐙",
    system_prompt: "",
    mcp_servers: [],
    tool_allow: "",
    tool_deny: "",
    subagents: [],
    active_session_count: 0,
    pinned: true,
    backend: "claude-code",
    credential_id: null,
    is_system: true,
    archived: false,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    ...o,
  });

const session = (o: Partial<SessionInfo> = {}) =>
  ({
    id: "s1",
    name: "ideas",
    working_dir: "/tmp",
    status: "idle",
    created_at: "2026-01-01T00:00:00Z",
    message_count: 0,
    agent_id: "ag1",
    origin: "user",
    backend: "claude-code",
    credential_id: null,
    archived: false,
    ...o,
  }) as SessionInfo;

const AGENTS = [
  agent(),
  agent({ id: "ag2", name: "Researcher", is_system: false }),
];
const SESSIONS = [
  session(),
  session({ id: "s2", name: "notes" }),
  session({ id: "s3", name: "papers", agent_id: "ag2" }),
];

let fetchMock: ReturnType<typeof vi.fn>;

/** Mount with the server already answering — the section is the sidebar's
 * data orchestrator, so it fetches agents/sessions/backends on its own. */
function mount() {
  useSessionStore.setState({
    token: "tok",
    agents: [],
    sessions: [],
    activeAgentId: null,
    activeSessionId: null,
    credentials: [],
    mainView: "chat",
    sidebarCollapsed: false,
  });
  return render(<SidebarAgents />);
}

const jsonRes = (body: unknown) =>
  new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });

beforeEach(() => {
  useSessionStore.setState({ ...useSessionStore.getInitialState(), accountGeneration: useSessionStore.getState().accountGeneration + 1 });
  fetchMock = vi.fn(async (url: RequestInfo | URL) => {
    const u = String(url);
    if (u.includes("/api/agents")) return jsonRes(AGENTS);
    if (u.includes("/api/sessions")) return jsonRes(SESSIONS);
    if (u.includes("/api/backends")) return jsonRes(backendCatalogFixture(["claude-code"]));
    return jsonRes([]);
  });
  vi.stubGlobal("fetch", fetchMock);
});

describe("SidebarAgents archive confirmation", () => {
  async function moveFirstPin(container: HTMLElement, name: string, count: number, position = 2) {
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      const row = this.querySelector(".agent-item") ?? this;
      const index = [...container.querySelectorAll(".agent-item")].indexOf(row);
      return new DOMRect(0, Math.max(0, index) * 40, 240, 40);
    });
    const first = container.querySelector<HTMLElement>(".agent-item")!;
    first.focus();
    fireEvent.keyDown(first, { key: " ", code: "Space" });
    await waitFor(() => expect(container.querySelector(".dragging")).not.toBeNull());
    for (let index = 1; index < position; index++) {
      fireEvent.keyDown(first, { key: "ArrowDown", code: "ArrowDown" });
      await screen.findByText(`${name} moved to position ${index + 1} of ${count}.`);
    }
    fireEvent.keyDown(first, { key: " ", code: "Space" });
    await waitFor(() => expect(fetchMock.mock.calls.some(([, init]) => (init as RequestInit)?.method === "PUT")).toBe(true));
  }

  it.each(["receipt-first", "all-first"])("All opened during ordering retains its archive with %s and failed confirmation", async (arrival) => {
    const first = agent({ id: "a", name: "Alpha", is_system: false, pinned: true, pin_order: 1 });
    const second = agent({ id: "b", name: "Beta", is_system: false, pinned: true, pin_order: 2 });
    const order = deferred<Response>();
    const initialAll = deferred<Response>();
    const confirmation = deferred<Response>();
    let fullReads = 0;
    fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
      if (init?.method === "PUT") return order.promise;
      if (String(url).includes("include_archived=true")) return ++fullReads === 1 ? initialAll.promise : confirmation.promise;
      if (String(url).endsWith("/api/agents")) return jsonRes([first, second]);
      return jsonRes([]);
    });
    const { container } = mount();
    await screen.findByText("Alpha");
    await moveFirstPin(container, "Alpha", 2);
    act(() => useSessionStore.setState({ mainView: "agent-form", pageTab: "all" }));
    render(<AgentFormPage onToggleSidebar={() => {}} />);
    await waitFor(() => expect(fullReads).toBe(1));
    if (arrival === "all-first") {
      await act(async () => initialAll.resolve(jsonRes([{ ...first, archived: true }, { ...second, pin_order: 1 }])));
      expect(screen.getByRole("button", { name: "Restore" })).toBeVisible();
    }
    await act(async () => order.resolve(jsonRes([{ ...second, pin_order: 1 }, { ...first, pin_order: 2 }])));
    await waitFor(() => expect(fullReads).toBe(2));
    if (arrival === "receipt-first") await act(async () => initialAll.resolve(jsonRes([{ ...first, archived: true }, { ...second, pin_order: 1 }])));
    await act(async () => confirmation.resolve(new Response("{}", { status: 503 })));
    expect(screen.getByRole("button", { name: "Restore" })).toBeVisible();
    expect(useSessionStore.getState().agents.map((row) => row.id)).toEqual([second.id]);
    expect(useSessionStore.getState().archivedAgents.map((row) => row.id)).toEqual([first.id]);
    expect(screen.getByRole("button", { name: "All 2" })).toBeVisible();
    expect(useSessionStore.getState().archivedAgentsRead).toEqual({ loaded: true, loading: false, invalidated: false, error: null });
  });

  it.each(["before", "during"])("a failed sidebar pin confirms All requested %s the write", async (when) => {
    const rows = [agent(), agent({ id: "ag2", name: "Researcher", is_system: false })];
    let archived = false;
    const reply = deferred<Response>();
    fetchMock.mockImplementation(async (url: unknown) => {
      if (String(url).endsWith("/unpin")) return reply.promise;
      if (String(url).includes("include_archived=true")) return jsonRes([rows[0], { ...rows[1], archived }]);
      if (String(url).endsWith("/api/agents")) return jsonRes(archived ? [rows[0]] : rows);
      return jsonRes([]);
    });
    mount();
    await screen.findByText("Researcher");
    if (when === "during") fireEvent.click(screen.getByLabelText("Unpin Researcher from the sidebar"));
    act(() => useSessionStore.setState({ mainView: "agent-form", pageTab: "all" }));
    render(<AgentFormPage onToggleSidebar={() => {}} />);
    await screen.findByRole("button", { name: "All 2" });
    if (when === "before") fireEvent.click(screen.getAllByLabelText("Unpin Researcher from the sidebar")[0]);
    await act(async () => { archived = true; reply.resolve(new Response("{}", { status: 503 })); });
    await screen.findByRole("button", { name: "Restore" });
    expect(screen.getByRole("button", { name: "All 2" })).toBeVisible();
  });

  it("a successful ordering confirmation cannot rewind All completed after that GET began", async () => {
    const first = agent({ id: "a", name: "Alpha", is_system: false, pinned: true, pin_order: 1 });
    const second = agent({ id: "b", name: "Beta", is_system: false, pinned: true, pin_order: 2 });
    const order = deferred<Response>();
    const confirmation = deferred<Response>();
    let fullReads = 0;
    fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
      if (init?.method === "PUT") return order.promise;
      if (String(url).includes("include_archived=true")) {
        fullReads++;
        if (fullReads === 2) return confirmation.promise;
        return jsonRes(fullReads === 1 ? [first, second] : [{ ...first, archived: true }, { ...second, pin_order: 1 }]);
      }
      if (String(url).endsWith("/api/agents")) return jsonRes([first, second]);
      return jsonRes([]);
    });
    const { container } = mount();
    await screen.findByText("Alpha");
    act(() => useSessionStore.setState({ mainView: "agent-form", pageTab: "all" }));
    render(<AgentFormPage onToggleSidebar={() => {}} />);
    await screen.findByRole("button", { name: "All 2" });
    await moveFirstPin(container, "Alpha", 2);
    await act(async () => order.resolve(jsonRes([{ ...second, pin_order: 1 }, { ...first, pin_order: 2 }])));
    await waitFor(() => expect(fullReads).toBe(2));
    await act(async () => { await refreshAgents(undefined, "all"); });
    expect(screen.getByRole("button", { name: "Restore" })).toBeVisible();
    await act(async () => confirmation.resolve(jsonRes([first, second])));
    expect(screen.getByRole("button", { name: "Restore" })).toBeVisible();
    expect(useSessionStore.getState().agents.map((row) => row.id)).toEqual(["b"]);
    expect(useSessionStore.getState().archivedAgents.map((row) => row.id)).toEqual(["a"]);
    expect(useSessionStore.getState().archivedAgentsRead).toEqual({ loaded: true, loading: false, invalidated: false, error: null });
  });

  it.each(["success", "failure"])("a later failed keyboard sort recovers while the earlier %s confirmation waits", async (earlier) => {
    const rows = ["Alpha", "Beta", "Gamma"].map((name, index) => agent({ id: name, name, is_system: false, pinned: true, pin_order: index + 1 }));
    const firstReply = deferred<Response>();
    const secondReply = deferred<Response>();
    const firstConfirmation = deferred<Response>();
    const actual = earlier === "success" ? [{ ...rows[1], pin_order: 1 }, { ...rows[0], pin_order: 2 }, rows[2]] : rows;
    let writes = 0;
    let fullReads = 0;
    fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
      if (init?.method === "PUT") return ++writes === 1 ? firstReply.promise : secondReply.promise;
      if (String(url).includes("include_archived=true")) return ++fullReads === 2 ? firstConfirmation.promise : jsonRes(fullReads === 1 ? rows : actual);
      if (String(url).endsWith("/api/agents")) return jsonRes(rows);
      return jsonRes([]);
    });
    const { container } = mount();
    await screen.findByText("Alpha");
    act(() => useSessionStore.setState({ mainView: "agent-form", pageTab: "all" }));
    render(<AgentFormPage onToggleSidebar={() => {}} />);
    await screen.findByRole("button", { name: "All 3" });
    await moveFirstPin(container, "Alpha", 3);
    await moveFirstPin(container, "Beta", 3, 3);
    await waitFor(() => expect(writes).toBe(2));
    await act(async () => firstReply.resolve(earlier === "success" ? jsonRes(actual) : new Response("{}", { status: 503 })));
    await waitFor(() => expect(fullReads).toBe(2));
    await act(async () => secondReply.resolve(new Response("{}", { status: 503 })));
    await waitFor(() => expect(fullReads).toBe(3));
    expect([...container.querySelectorAll(".agent-item")].map((row) => row.querySelector(".agent-name")?.textContent)).toEqual(actual.map((row) => row.name));
    await act(async () => firstConfirmation.resolve(jsonRes(actual)));
    expect([...container.querySelectorAll(".agent-item")].map((row) => row.querySelector(".agent-name")?.textContent)).toEqual(actual.map((row) => row.name));
    expect(useSessionStore.getState().archivedAgentsRead).toEqual({ loaded: true, loading: false, invalidated: false, error: null });
  });

  it.each(["success", "failure"])("a keyboard order %s confirms an offline archive without losing All", async (result) => {
    const rows = [agent({ pinned: true, pin_order: 1 }),
      agent({ id: "ag2", name: "Researcher", is_system: false, pinned: true, pin_order: 2 }),
      agent({ id: "ag3", name: "Retired elsewhere", is_system: false, pinned: true, pin_order: 3 })];
    let archived = false;
    fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
      if (init?.method === "PUT") {
        archived = true;
        return result === "success" ? jsonRes([rows[1], rows[0]]) : new Response("{}", { status: 503 });
      }
      if (String(url).includes("include_archived=true")) return jsonRes([rows[1], rows[0], { ...rows[2], archived }]);
      if (String(url).endsWith("/api/agents")) return jsonRes(archived ? [rows[1], rows[0]] : rows);
      return jsonRes([]);
    });
    const { container } = mount();
    await screen.findByText("Researcher");
    act(() => useSessionStore.setState({ mainView: "agent-form", pageTab: "all" }));
    render(<AgentFormPage onToggleSidebar={() => {}} />);
    await screen.findByRole("button", { name: "All 3" });
    await moveFirstPin(container, "Octo", 3);
    await screen.findByRole("button", { name: "Restore" });
    expect(screen.getByRole("button", { name: "All 3" })).toBeVisible();
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("SidebarAgents fold state", () => {
  it("renders every agent folded on load — no session list is spilled open", async () => {
    const { container } = mount();
    await waitFor(() => expect(screen.getByText("Octo")).toBeTruthy());
    expect(screen.getByText("Researcher")).toBeTruthy();

    expect(container.querySelectorAll(".session-rail")).toHaveLength(0);
    expect(container.querySelectorAll(".session-item")).toHaveLength(0);
    expect(screen.queryByText("ideas")).toBeNull();
    // Every caret still points right.
    const carets = container.querySelectorAll(".agent-fold");
    expect(carets).toHaveLength(2);
    carets.forEach((c) => expect(c.className).not.toContain("rotate-90"));
  });

  it("still selects a default agent — it just doesn't unfold it", async () => {
    const { container } = mount();
    await waitFor(() =>
      expect(useSessionStore.getState().activeAgentId).toBe("ag1")
    );
    expect(container.querySelectorAll(".session-item")).toHaveLength(0);
  });

  it("unfolds on click, and folds again on a second click", async () => {
    const { container } = mount();
    await waitFor(() => expect(screen.getByText("Octo")).toBeTruthy());

    const octo = screen.getByText("Octo").closest(".agent-item") as HTMLElement;
    fireEvent.click(octo);

    await waitFor(() =>
      expect(container.querySelectorAll(".session-item")).toHaveLength(2)
    );
    // Only the clicked agent opened; the other agent's session stays hidden.
    expect(screen.getByText("ideas")).toBeTruthy();
    expect(screen.queryByText("papers")).toBeNull();
    expect(
      (container.querySelector(".agent-fold") as HTMLElement).className
    ).toContain("rotate-90");

    fireEvent.click(octo);
    await waitFor(() =>
      expect(container.querySelectorAll(".session-item")).toHaveLength(0)
    );
  });

  it("expands the whole sidebar when an agent is clicked on the icon rail", async () => {
    const { container } = mount();
    await waitFor(() => expect(screen.getByText("Researcher")).toBeTruthy());
    useSessionStore.getState().setSidebarCollapsed(true);

    const row = screen
      .getByText("Researcher")
      .closest(".agent-item") as HTMLElement;
    fireEvent.click(row);

    // A fold toggle would be invisible from the rail, so the click means
    // "show me this agent": the sidebar opens and the agent comes with it.
    await waitFor(() =>
      expect(useSessionStore.getState().sidebarCollapsed).toBe(false)
    );
    expect(screen.getByText("papers")).toBeTruthy();
    expect(useSessionStore.getState().activeAgentId).toBe("ag2");

    // And now that it's expanded, clicking again folds as it always did.
    fireEvent.click(row);
    await waitFor(() =>
      expect(container.querySelectorAll(".session-item")).toHaveLength(0)
    );
    expect(useSessionStore.getState().sidebarCollapsed).toBe(false);
  });

  it("keeps an application's own agent conversations out of the rail", async () => {
    // An app that chats with an agent all day would otherwise bury the
    // user's sessions — and make the agent look permanently busy for work
    // nobody started (app-agent-access.md §7).
    fetchMock.mockImplementation(async (url: RequestInfo | URL) => {
      const u = String(url);
      if (u.includes("/api/agents")) return jsonRes(AGENTS);
      if (u.includes("/api/sessions"))
        return jsonRes([
          ...SESSIONS,
          session({
            id: "c1",
            name: "SmartReader — 09:12",
            origin: "app",
            app_id: "app1",
            status: "running",
          }),
        ]);
      if (u.includes("/api/backends")) return jsonRes(backendCatalogFixture(["claude-code"]));
      return jsonRes([]);
    });
    const { container } = mount();
    await waitFor(() => expect(screen.getByText("Octo")).toBeTruthy());

    // Not even as a running badge on the agent row.
    expect(container.querySelector(".agent-running")).toBeNull();

    fireEvent.click(screen.getByText("Octo").closest(".agent-item") as HTMLElement);
    await waitFor(() =>
      expect(container.querySelectorAll(".session-item")).toHaveLength(2)
    );
    expect(screen.queryByText("SmartReader — 09:12")).toBeNull();
  });

  it("unfolds the agent whose new-session + was pressed", async () => {
    const { container } = mount();
    await waitFor(() => expect(screen.getByText("Researcher")).toBeTruthy());

    const row = screen
      .getByText("Researcher")
      .closest(".agent-item") as HTMLElement;
    fireEvent.click(row.querySelector(".btn-session-add") as HTMLElement);

    await waitFor(() =>
      expect(container.querySelector(".session-create")).toBeTruthy()
    );
    expect(screen.getByText("papers")).toBeTruthy();
    // Octo stayed folded.
    expect(screen.queryByText("ideas")).toBeNull();
  });
});

describe("SidebarAgents pins (sidebar-pins.md)", () => {
  function mountWith(agents: Agent[], sessions: SessionInfo[], extra = {}) {
    fetchMock.mockImplementation(async (url: RequestInfo | URL) => {
      const u = String(url);
      if (u.includes("/api/agents")) return jsonRes(agents);
      if (u.includes("/api/sessions")) return jsonRes(sessions);
      if (u.includes("/api/backends")) return jsonRes(backendCatalogFixture(["claude-code"]));
      return jsonRes([]);
    });
    useSessionStore.setState({
      token: "tok",
      agents,
      sessions,
      activeAgentId: null,
      activeSessionId: null,
      credentials: [],
      mainView: "chat",
      sidebarCollapsed: false,
      pendingQuestions: {},
      ...extra,
    });
    return render(<SidebarAgents />);
  }

  const names = (container: HTMLElement) =>
    [...container.querySelectorAll(".agent-name")].map((n) => n.textContent);

  it("lists only pinned agents, in pin order", async () => {
    const { container } = mountWith(
      [
        agent({ pinned: true, pin_order: 2 }),
        agent({ id: "ag2", name: "Researcher", is_system: false, pinned: true, pin_order: 1 }),
        agent({ id: "ag3", name: "Quiet", is_system: false, pinned: false, pin_order: 3 }),
      ],
      []
    );
    await waitFor(() => expect(names(container)).toEqual(["Researcher", "Octo"]));
  });

  it("an unpinned agent shows, dimmed, while it's running, asking, or open", async () => {
    const agents = [
      agent({ pinned: true, pin_order: 1 }),
      agent({ id: "ag2", name: "Runner", is_system: false, pinned: false }),
      agent({ id: "ag3", name: "Asker", is_system: false, pinned: false }),
      agent({ id: "ag4", name: "Opened", is_system: false, pinned: false }),
      agent({ id: "ag5", name: "Quiet", is_system: false, pinned: false }),
      agent({ id: "ag6", name: "AppBusy", is_system: false, pinned: false }),
    ];
    const sessions = [
      session({ id: "r", agent_id: "ag2", status: "running" }),
      session({ id: "q", agent_id: "ag3" }),
      session({ id: "o", agent_id: "ag4" }),
      session({ id: "z", agent_id: "ag5" }),
      // An application's conversation running doesn't count.
      session({ id: "ap", agent_id: "ag6", status: "running", origin: "app" }),
    ];
    const { container } = mountWith(agents, sessions, {
      activeSessionId: "o",
      pendingQuestions: { q: [{ question_id: "x", questions: [] }] },
    });
    await waitFor(() =>
      expect(names(container)).toEqual(["Octo", "Runner", "Asker", "Opened"])
    );
    expect(container.querySelectorAll(".agent-item.unpinned")).toHaveLength(3);
    // The agent that is only here because its session is open is unfolded,
    // so the open session is visible under it.
    await waitFor(() => expect(screen.getByText("ideas")).toBeTruthy());
  });

  it("uses the same running controls for the Default Agent and both pin states", async () => {
    const agents = [
      agent({ pinned: true }),
      agent({ id: "ag2", name: "Builder", is_system: false, pinned: true }),
      agent({ id: "ag3", name: "Runner", is_system: false, pinned: false }),
      agent({ id: "ag4", name: "Transient", is_system: false, pinned: false }),
    ];
    const sessions = [
      session({ id: "default", status: "running" }),
      session({ id: "build", agent_id: "ag2", status: "running", origin: "application" }),
      session({ id: "delegated", name: "Hidden delegate", agent_id: "ag2", status: "running", origin: "delegation" }),
      session({ id: "app", agent_id: "ag2", status: "running", origin: "app" }),
      session({ id: "open", agent_id: "ag3", status: "running" }),
      session({ id: "transient", agent_id: "ag4", status: "running" }),
    ];
    await act(async () => { mountWith(agents, sessions, { activeSessionId: "open" }); });
    const row = (name: string) => within(screen.getByText(name, { exact: true }).closest<HTMLElement>(".agent-item")!);

    for (const [name, count] of [["Octo", 1], ["Builder", 2], ["Runner", 1]] as const) {
      expect(row(name).getByText(`${count} running`)).toBeVisible();
      expect(row(name).getByRole("button", { name: `New session for ${name}` })).toBeVisible();
      expect(row(name).queryByRole("button", { name: /^(Pin|Unpin) / })).toBeNull();
    }
    fireEvent.click(screen.getByText("Builder", { exact: true }));
    expect(screen.queryByText("Hidden delegate")).toBeNull();

    const builderOnly = sessions.map((s) => s.id === "delegated" ? { ...s, status: "idle" as const } : s);
    act(() => useSessionStore.setState({ sessions: builderOnly }));
    expect(row("Builder").getByText("1 running")).toBeVisible();
    expect(row("Builder").queryByRole("button", { name: /Unpin/ })).toBeNull();

    act(() => useSessionStore.setState({
      sessions: sessions.map((s) => s.origin === "app" ? s : { ...s, status: "idle" }),
    }));
    expect(screen.queryByText(/\d+ running/)).toBeNull();
    expect(row("Octo").queryByRole("button", { name: /^(Pin|Unpin) / })).toBeNull();
    expect(row("Builder").getByRole("button", { name: "Unpin Builder from the sidebar" })).toBeVisible();
    expect(row("Runner").getByRole("button", { name: "Pin Runner to the sidebar" })).toBeVisible();
    expect(screen.queryByText("Transient", { exact: true })).toBeNull();
  });

  it("unpin POSTs; the Default Agent offers no unpin", async () => {
    const agents = [
      agent({ pinned: true, pin_order: 1 }),
      agent({ id: "ag2", name: "Researcher", is_system: false, pinned: true, pin_order: 2 }),
    ];
    const { container } = mountWith(agents, []);
    fetchMock.mockImplementation(async (url: RequestInfo | URL) =>
      String(url).endsWith("/ag2/unpin")
        ? jsonRes({ ...agents[1], pinned: false })
        : jsonRes([])
    );
    await waitFor(() => expect(names(container)).toEqual(["Octo", "Researcher"]));
    expect(screen.queryByLabelText("Unpin Octo from the sidebar")).toBeNull();

    fireEvent.click(screen.getByLabelText("Unpin Researcher from the sidebar"));
    await waitFor(() => expect(names(container)).toEqual(["Octo"]));
    // Still a live agent — only the shortcut went.
    expect(useSessionStore.getState().agents.map((a) => a.id)).toEqual(["ag1", "ag2"]);
  });

  it("the session button archives — nothing in the sidebar hard-deletes", async () => {
    const agents = [agent({ pinned: true, pin_order: 1 })];
    const sessions = [session({ id: "s1", name: "ideas" })];
    const { container } = mountWith(agents, sessions, {
      activeSessionId: "s1",
      archivedSessions: [],
    });
    fetchMock.mockImplementation(async () => new Response(null, { status: 204 }));
    // A pinned agent starts folded; unfold it to reach the session row.
    fireEvent.click(screen.getByText("Octo"));
    fireEvent.click(await screen.findByLabelText("Archive ideas"));

    await waitFor(() => expect(useSessionStore.getState().sessions).toEqual([]));
    const calls = fetchMock.mock.calls.map(([u, i]) => [
      String(u),
      (i as RequestInit | undefined)?.method,
    ]);
    expect(calls).toContainEqual([
      expect.stringContaining("/api/sessions/s1/archive?replace=false"),
      "POST",
    ]);
    expect(calls.some(([, m]) => m === "DELETE")).toBe(false);
    // It's kept among the archived, so it can still be opened and restored.
    expect(useSessionStore.getState().archivedSessions.map((x) => x.id)).toEqual(["s1"]);
    expect(useSessionStore.getState().activeSessionId).toBeNull();
    expect(container.querySelector(".btn-delete")).toBeNull();
  });
});
