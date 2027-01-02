import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { ChatView } from "./ChatView";
import { mockChatViewport } from "./chatViewport.test-support";
import { VirtuosoMockContext } from "react-virtuoso";
import type { ModelSettings } from "../api";
import { useSessionStore, type SessionInfo } from "../stores/sessionStore";
import { schedules } from "../lib/scheduleList";
import { sessions } from "../lib/sessionList";
import commandCasesData from "../../../tests/fixtures/wiki-command-cases.json";
import { deferred } from "../test-support/deferred";
import { antigravityCatalogFixture } from "../test-support/backendCatalog";
import { handleWsMessage } from "../hooks/useWebSocket";
import { applySessionSnapshot } from "../lib/hydrateSession";

const commandCases = commandCasesData;

const session = {
  id: "wiki-session", name: "Wiki chat", working_dir: "/tmp",
  created_at: "2026-10-12", status: "idle", backend: "codex", configuration_version: 0,
} as SessionInfo;

beforeEach(() => {
  mockChatViewport();
  useSessionStore.setState({
    token: "",
    accountGeneration: useSessionStore.getState().accountGeneration + 1,
    identity: null,
  });
  useSessionStore.setState({
    activeSessionId: session.id, sessions: [session], agents: [],
    messages: {}, streamingText: {}, dispatchUnavailable: {}, pendingQuestions: {},
    dispatchStates: {}, dispatchGeneration: null, retiredDispatchGenerations: [],
    pendingForks: {}, credentials: [],
  });
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });

it("opens a fresh Antigravity conversation from the restricted resume notice", async () => {
  useSessionStore.getState().setToken("resume-account");
  const old: SessionInfo = {
    ...session, agent_id: "agy-agent", backend: "antigravity-cli", defaults_source: "backend",
    claude_session_id: "older-native-history", has_inputs: true,
  };
  const fresh = { ...old, id: "fresh-agy-session", name: "Fresh chat", claude_session_id: null, has_inputs: false };
  useSessionStore.setState({
    sessions: [old], activeSessionId: old.id, mainView: "chat",
    backendCatalog: { status: "ready", catalog: { ...antigravityCatalogFixture(), available: ["antigravity-cli"] } },
  });
  applySessionSnapshot(old.id, { ...old, next_message_seq: 2, oldest_loaded_seq: 0, has_more_messages: false, dispatch_state: {
    generation: "resume-service", revision: 1, paused: false, active_request_id: null, active_operation: null, items: [],
  }, messages: [{ role: "user", type: "text", seq: 0, content: "Continue the earlier discussion" }, {
    role: "system", type: "recovery", seq: 1, content: {
      kind: "recovery", request_id: "original", phase: "diagnostic", code: "resume_tools_restricted",
      message: "Octopus HTTP MCP tools are restricted for this resumed conversation.",
    },
  }] });
  expect(useSessionStore.getState().messages[old.id]?.[1]?.recovery?.code).toBe("resume_tools_restricted");
  const writes: unknown[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string, init?: RequestInit) => {
    if (input === "/api/agents/agy-agent/sessions" && init?.method === "POST") {
      writes.push(JSON.parse(String(init.body)));
      return Response.json(fresh, { status: 201 });
    }
    if (input.includes("/models")) return Response.json({ models: [], models_verified: true });
    if (input.includes(`/api/sessions/${fresh.id}`) && !input.includes("/submissions")) {
      return Response.json({ ...fresh, messages: [] });
    }
    return Response.json({ items: [] });
  }));
  try {
    renderChat();
    // The test viewport does not certify initial positioning.
    fireEvent.click(screen.getByRole("button", { name: "Browse loaded content" }));
    fireEvent.click(await screen.findByRole("button", { name: "New chat in this directory" }));
    const dialog = await screen.findByRole("dialog", { name: "New chat in this directory" });
    expect(within(dialog).getByText(old.working_dir)).toBeVisible();
    fireEvent.click(within(dialog).getByRole("button", { name: "New session with Antigravity" }));
    await waitFor(() => expect(useSessionStore.getState().activeSessionId).toBe(fresh.id));
    expect(writes).toEqual([expect.objectContaining({ backend: "antigravity-cli", working_dir: old.working_dir })]);
    expect(useSessionStore.getState().sessions.find((row) => row.id === old.id)?.claude_session_id).toBe(old.claude_session_id);
    expect(useSessionStore.getState().sessions.find((row) => row.id === fresh.id)?.claude_session_id).toBeNull();
  } finally { vi.unstubAllGlobals(); }
});

it("shows the configured runtime default after clearing a conversation model", async () => {
  useSessionStore.getState().setToken("model-account");
  const selected = { ...session, model: "original-model", credential_id: "codex-login", defaults_source: "backend" } as SessionInfo;
  useSessionStore.setState({ sessions: [selected], activeSessionId: selected.id, mainView: "chat" });
  const fetchMock = vi.fn(async (_url: string, init?: RequestInit) => init?.method === "PATCH"
    ? Response.json({ ...selected, model: null, configuration_version: 1 })
    : Response.json({ models: [{ id: "first-candidate", name: "First candidate" }, { id: "cli-model", name: "CLI model" }],
      default_model: "cli-model" }));
  vi.stubGlobal("fetch", fetchMock);
  try {
    renderChat();
    const heading = screen.getByRole("button", { name: /Conversation settings: Codex · original-model/ });
    fireEvent.click(heading);
    await screen.findByRole("option", { name: "Engine default (CLI model)" });
    fireEvent.change(screen.getByLabelText("Model"), { target: { value: "" } });
    expect(heading).toHaveTextContent("original-model");
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    expect(await screen.findByRole("button", { name: /Conversation settings: Codex · CLI model/ })).toBeVisible();
    expect(fetchMock.mock.calls.filter(([url]) => url.includes("/models"))).toEqual([
      ["/api/backends/codex/models?credential_id=codex-login&saved_model=original-model", expect.any(Object)],
    ]);
  } finally { vi.unstubAllGlobals(); }
});

it("updates the Antigravity heading when the settings dialog receives a target refusal without a model list", async () => {
  useSessionStore.getState().setToken("model-account");
  const selected: SessionInfo = { ...session, backend: "antigravity-cli", model: "fixture-next", defaults_source: "backend" };
  useSessionStore.setState({ sessions: [selected], activeSessionId: selected.id, mainView: "chat",
    backendCatalog: { status: "ready", catalog: antigravityCatalogFixture() } });
  const message = "model from session override. Antigravity could not verify the selected model. Edit session /model settings.";
  const savedReads: boolean[] = [];
  let refused = false;
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    const url = new URL(String(input), window.location.origin);
    const preview = JSON.parse(url.searchParams.get("preview") ?? "{}");
    if (preview.mode === "update") refused = true;
    if (preview.mode === "saved") savedReads.push(refused);
    if (url.pathname.endsWith("/models")) return Response.json({
      models: refused ? [] : [{ id: "fixture-next", name: "Fixture Next" }],
      models_verified: !refused, selected_model_verified: !refused,
      catalog_error: refused ? "Antigravity could not verify the selected model." : null,
      effective_configuration: {
        model: { value: "fixture-next", source: "session" },
        reasoning_effort: { value: null, source: "host" }, service_tier: { value: null, source: "host" },
        credential_id: { value: null, source: "host" },
        issue: refused ? { field: "model", message } : null,
      },
    });
    return Response.json([]);
  }));
  try {
    renderChat();
    const heading = screen.getByRole("button", { name: /Conversation settings: Antigravity · fixture-next/ });
    await waitFor(() => expect(savedReads).toEqual([false]));
    expect(heading).not.toHaveAttribute("title", message);
    fireEvent.click(heading);
    expect(await screen.findByText(message)).toBeVisible();
    await waitFor(() => expect(heading).toHaveAttribute("title", message));
    expect(savedReads).toEqual([false, true]);
  } finally { vi.unstubAllGlobals(); }
});

it("keeps each login's confirmed CLI default when returning to an earlier conversation", async () => {
  useSessionStore.getState().setToken("model-account");
  const first = { ...session, id: "first", credential_id: "login-a", defaults_source: "backend" } as SessionInfo;
  const second = { ...first, id: "second", credential_id: "login-b" };
  useSessionStore.setState({ sessions: [first, second], activeSessionId: first.id, mainView: "chat" });
  const fetchMock = vi.fn(async (url: string) => {
    const name = String(url).includes("login-a") ? "Model A" : "Model B";
    return Response.json({ models: [{ id: "cli-model", name }], default_model: "cli-model" });
  });
  vi.stubGlobal("fetch", fetchMock);
  try {
    renderChat();
    for (const [id, name] of [[first.id, "Model A"], [second.id, "Model B"]]) {
      act(() => useSessionStore.setState({ activeSessionId: id }));
      fireEvent.click(screen.getByRole("button", { name: "Conversation settings: Codex · Default" }));
      await screen.findByRole("option", { name: `Engine default (${name})` });
      fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
      expect(screen.getByRole("button", { name: `Conversation settings: Codex · ${name}` })).toBeVisible();
    }
    act(() => useSessionStore.setState({ activeSessionId: first.id }));
    expect(screen.getByRole("button", { name: "Conversation settings: Codex · Model A" })).toBeVisible();
    expect(fetchMock.mock.calls.filter(([url]) => String(url).includes("/models"))).toHaveLength(2);
  } finally { vi.unstubAllGlobals(); }
});

it.each([[200, false], [400, false], [200, true], [400, true]] as const)(
  "keeps a reopened model draft through real store return (%s, new save already pending: %s)", async (status, newPending) => {
  useSessionStore.getState().setToken("model-account");
  const selected: SessionInfo = { ...session, model: "original-model", reasoning_effort: null,
    service_tier: null, credential_id: null, defaults_source: "backend" };
  const reasoningEfforts = ["low", "high"];
  const serviceTiers = ["default", "fast"];
  const catalog = {
    models: [
      { id: "original-model", name: "Original Model" },
      { id: "old-model", name: "Old Model" },
      { id: "new-model", name: "New Model" },
    ].map((model) => ({ ...model, reasoning_efforts: reasoningEfforts, service_tiers: serviceTiers,
      reasoning_effort_support: "supported" as const, service_tier_support: "supported" as const })),
    reasoning_efforts: reasoningEfforts, service_tiers: serviceTiers,
  } satisfies ModelSettings;
  let saved: SessionInfo = selected;
  useSessionStore.setState({ sessions: [selected], activeSessionId: selected.id, mainView: "chat", dispatchGeneration: "model-service" });
  type Save = {
    body: Pick<SessionInfo, "model"> & Partial<Pick<SessionInfo, "reasoning_effort">> & {
      expected_backend: string;
      expected_configuration_version: number;
    };
    reply: ReturnType<typeof deferred<Response>>;
  };
  const saves: Save[] = [];
  const accept = ({ body, reply }: Save) => {
    const { expected_backend, expected_configuration_version, ...changes } = body;
    expect(expected_backend).toBe(saved.backend);
    expect(expected_configuration_version).toBe(saved.configuration_version);
    const updated = { ...saved, ...changes, configuration_version: saved.configuration_version + 1 };
    const model = catalog.models.find((option) => option.id === updated.model);
    expect(model).toBeDefined();
    if (updated.reasoning_effort) expect(model?.reasoning_efforts).toContain(updated.reasoning_effort);
    saved = updated;
    reply.resolve(Response.json(saved));
  };
  vi.stubGlobal("fetch", vi.fn(async (url: unknown, init?: RequestInit) => {
    if (init?.method === "PATCH") {
      const reply = deferred<Response>();
      saves.push({ body: JSON.parse(String(init.body)), reply });
      return reply.promise;
    }
    if (String(url).endsWith("/info")) return Response.json(saved);
    return Response.json(catalog);
  }));
  try {
    renderChat();
    const open = () => fireEvent.click(screen.getByRole("button", { name: /Conversation settings:/ }));
    const settings = () => within(screen.getByRole("dialog"));
    open();
    const initial = settings();
    await waitFor(() => expect(initial.getByLabelText("Model")).toBeEnabled());
    fireEvent.change(initial.getByLabelText("Model"), { target: { value: "old-model" } });
    fireEvent.change(initial.getByLabelText("Reasoning effort"), { target: { value: "high" } });
    fireEvent.click(initial.getByRole("button", { name: "Apply" }));
    expect(saves).toHaveLength(1);
    expect(saves[0].body).toEqual({
      model: "old-model", reasoning_effort: "high", expected_backend: "codex", expected_configuration_version: 0,
    });
    act(() => {
      useSessionStore.getState().openManage("connectors");
      useSessionStore.getState().showChat();
    });
    open();
    const draft = settings();
    const model = draft.getByLabelText("Model");
    await waitFor(() => expect(model).toBeEnabled());
    fireEvent.change(model, { target: { value: "new-model" } });
    if (newPending) fireEvent.click(draft.getByRole("button", { name: "Apply" }));
    await act(async () => {
      if (status === 200) accept(saves[0]);
      else saves[0].reply.resolve(Response.json({ detail: "Old opening refusal" }, { status }));
    });
    expect(useSessionStore.getState().sessions[0]).toMatchObject(saved);
    const current = settings();
    expect(current.getByLabelText("Model")).toHaveValue("new-model");
    expect(current.getByLabelText("Reasoning effort")).toHaveValue("");
    const save = current.getByRole("button", { name: "Apply" });
    if (newPending) expect(save).toBeDisabled();
    else expect(save).toBeEnabled();
    expect(screen.queryByText("Old opening refusal")).toBeNull();
    expect(useSessionStore.getState().messages[session.id] ?? []).toEqual([]);
    if (!newPending) fireEvent.click(save);
    expect(saves).toHaveLength(2);
    expect(saves[1].body).toEqual({ model: "new-model", expected_backend: "codex", expected_configuration_version: 0 });
    if (status === 200) {
      await act(async () => saves[1].reply.resolve(Response.json({
        detail: { code: "configuration_version_conflict" },
      }, { status: 409 })));
      expect(await settings().findByText("Current saved settings")).toBeVisible();
      expect(settings().getByLabelText("Model")).toHaveValue("new-model");
      expect(settings().getByLabelText("Reasoning effort")).toHaveValue("high");
      expect(saves).toHaveLength(2);
      fireEvent.click(settings().getByRole("button", { name: "Apply changes" }));
      expect(saves[2].body).toEqual({ model: "new-model", expected_backend: "codex", expected_configuration_version: 1 });
    }
    await act(async () => accept(saves.at(-1)!));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(useSessionStore.getState().messages[session.id]).toEqual([expect.objectContaining({ type: "notice", content: "Conversation settings apply from the next turn." })]);
  } finally { vi.unstubAllGlobals(); }
}, 10_000);

it("keeps unsent text until deletion is confirmed and cannot carry it into another session", () => {
  const { input } = setup();
  fireEvent.change(input, { target: { value: "Private unfinished input" } });
  expect(input).toHaveValue("Private unfinished input");
  // A request or failed DELETE does not mutate the confirmed list.
  act(() => useSessionStore.setState({ sessionRead: { loaded: true, loading: false, stale: true, error: "Delete failed" } }));
  expect(input).toHaveValue("Private unfinished input");
  act(() => { sessions.remove(session.id); });
  expect(useSessionStore.getState().activeSessionId).toBeNull();
  act(() => {
    useSessionStore.setState({ sessions: [{ ...session, id: "next-session" }], activeSessionId: "next-session" });
  });
  expect(screen.getByRole("textbox")).toHaveValue("");
});

it("does not confuse a live-list omission after remote archive with confirmed deletion", () => {
  const { input } = setup();
  fireEvent.change(input, { target: { value: "Keep this archived conversation draft" } });
  act(() => useSessionStore.setState({ sessions: [], archivedSessions: [] }));
  act(() => useSessionStore.setState({ sessions: [{ ...session, id: "other" }],
    archivedSessions: [{ ...session, archived: true }], activeSessionId: "other" }));
  expect(screen.getByRole("textbox")).toHaveValue("Keep this archived conversation draft");
});

it.each(["refused", "unknown", "failed"])("retires a pending submission draft when deletion precedes its %s receipt", async (kind) => {
  type Reply = Exclude<Awaited<ReturnType<Parameters<typeof ChatView>[0]["sendMessage"]>>, void>;
  let resolve!: (reply: Reply) => void;
  let reject!: (error: Error) => void;
  const pending = new Promise<Reply>((done, fail) => { resolve = done; reject = fail; });
  const { input, send } = setup(() => pending);
  fireEvent.change(input, { target: { value: "Do not resurrect this deleted input" } });
  fireEvent.click(send);
  act(() => { sessions.remove(session.id); });
  act(() => useSessionStore.setState({ sessions: [{ ...session, id: "other" }], activeSessionId: "other" }));
  await act(async () => {
    if (kind === "failed") reject(new Error("transport gone"));
    else resolve({ accepted: false, clientRequestId: "late", ...(kind === "unknown" ? { state: "unknown" as const } : {}), message: "late refusal" });
  });
  expect(screen.queryByText("Do not resurrect this deleted input")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Restore draft" })).not.toBeInTheDocument();
  expect(screen.getByRole("textbox")).toHaveValue("");
});

it("does not restore schedules deleted during a slash-command creation", async () => {
  useSessionStore.getState().setToken("schedule-token");
  const old = { id: "old", name: "old", enabled: true } as ReturnType<typeof useSessionStore.getState>["schedules"][number];
  useSessionStore.setState({ sessions: [{ ...session, agent_id: "owner" }], activeSessionId: session.id, schedules: [old] });
  useSessionStore.getState().applyDispatchState(session.id, {
    generation: "schedule-service", revision: 1, paused: false, active_request_id: null, active_operation: null, items: [],
  });
  let finish!: (response: Response) => void;
  let serverRows = [old];
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST" && url.endsWith("/from_text")) return new Promise<Response>((resolve) => { finish = resolve; });
    return Response.json(url.endsWith("/api/schedules") ? serverRows : []);
  });
  vi.stubGlobal("fetch", fetch);
  try {
    const { input, send } = setup();
    fireEvent.change(input, { target: { value: "/schedule tomorrow remind me" } });
    fireEvent.click(send);
    await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.endsWith("/from_text"))).toBe(true));
    serverRows = [];
    await act(async () => { schedules.changed(); });
    await waitFor(() => expect(useSessionStore.getState().schedules).toEqual([]));
    const created = { ...old, id: "new", name: "Reminder", origin_session_id: session.id,
      timezone: "Asia/Taipei", recurrence_label: "Once on 2030-01-02 at 02:00:00+08:00" };
    serverRows = [created];
    await act(async () => { finish(Response.json(created)); });
    await waitFor(() => expect(useSessionStore.getState().schedules.map((row) => row.id)).toEqual(["new"]));
    expect(useSessionStore.getState().messages[session.id].some((message) =>
      String(message.content).includes('Scheduled "Reminder" — Once on 2030-01-02 at 02:00:00+08:00 (Asia/Taipei). This conversation'))).toBe(true);
    const call = fetch.mock.calls.find(([url]) => url.endsWith("/from_text"))!;
    expect(call[0]).toContain("/api/agents/owner/");
    expect(JSON.parse(String(call[1]?.body))).toMatchObject({ session_id: session.id, text: "tomorrow remind me", timezone: expect.any(String) });
  } finally { act(() => useSessionStore.getState().setToken("")); vi.unstubAllGlobals(); }
});

it("keeps correction separate from paused results and resumes only on the explicit button", async () => {
  const paused = {
    generation: "service-ui", revision: 1, paused: true, active_request_id: "correction", active_operation: "message" as const,
    items: [{ request_id: "bg-1", operation: "message" as const, source: "bg", summary: "background result", priority: false }],
  };
  useSessionStore.getState().applyDispatchState(session.id, paused);
  const resume = vi.fn(async () => new Response(JSON.stringify({ ...paused, revision: 2, paused: false })));
  vi.stubGlobal("fetch", resume);
  const { input, send, sendMessage } = setup();
  expect(screen.getByText("Paused · 1 pending")).toBeTruthy();
  expect(screen.getByText("Background task")).toBeTruthy();
  fireEvent.change(input, { target: { value: "correct the direction" } });
  fireEvent.click(send);
  expect(sendMessage).toHaveBeenCalledWith(session.id, "correct the direction", undefined, undefined, expect.any(String), undefined, session.backend);
  expect(useSessionStore.getState().dispatchStates[session.id].paused).toBe(true);
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Resume processing" })));
  expect(useSessionStore.getState().dispatchStates[session.id].paused).toBe(false);
  expect(resume).toHaveBeenCalledWith(expect.stringContaining(`/api/sessions/${session.id}/dispatch/resume`),
    expect.objectContaining({ method: "POST" }));
  vi.unstubAllGlobals();
});

it("shows pause independently while a correction runs, including an empty pending queue", () => {
  useSessionStore.setState({ sessions: [{ ...session, status: "running" }] });
  useSessionStore.getState().applyDispatchState(session.id, {
    generation: "service-ui", revision: 1, paused: true, active_request_id: "correction", active_operation: "message" as const, items: [],
    stop_target: { kind: "request", request_id: "correction", attempt_id: null, revision: 1 },
  });
  const sendMessage = vi.fn();
  render(<ChatView sendMessage={sendMessage} interrupt={vi.fn()}
    answerQuestion={vi.fn()} connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />);
  expect(screen.getByText("running")).toBeTruthy();
  expect(screen.getByText("Paused · 0 pending")).toBeTruthy();
  expect(screen.getByRole("button", { name: "Resume processing" })).toBeTruthy();
  expect(screen.getByText(/Your next message takes priority/)).toBeTruthy();
  expect(screen.getByRole("button", { name: "Stop" })).toBeTruthy();
});

it("shows the current attempt's idle warning in the heading and preserves a later clear", () => {
  useSessionStore.setState({ sessions: [{ ...session, status: "running" }], activeAttempts: {} });
  const request = { request_id: "original-request", attempt_id: "first-attempt" };
  const warning = { attempt_id: request.attempt_id, after_seconds: 300, idle_seconds: 303,
    idle_limit_seconds: 1800, idle_policy_source: "profile", in_flight: "Tool · inspect" };
  const dispatch = { generation: "service-ui", revision: 1, paused: false, active_request_id: request.request_id,
    active_operation: "message", items: [], stop_target: { ...request, kind: "request", revision: 1 }, idle_warning: warning };
  const activity = { attempt_id: request.attempt_id, idle_limit_seconds: 1800, idle_policy_source: "profile",
    warning_seconds: 300, overall_limit_seconds: 0, coverage: "root", unconfirmed_calls: 2,
    last_activity_scope: "root", last_activity_at: "2026-12-15T12:30:00+00:00" };
  const snapshot = { status: "running", messages: [], dispatch_state: { ...dispatch, activity }, active_attempt: request };
  act(() => { applySessionSnapshot(session.id, snapshot); });
  renderChat();
  const label = "No validated activity for 303s.";
  expect(screen.getByText(/Idle limit 1800s \(profile\)/)).toBeVisible();
  const notice = screen.getByText(label);
  expect(notice).toBeVisible();
  expect(notice.closest('[role="status"]')).toBeTruthy();
  expect(screen.getByText("Last observed in progress: Tool · inspect.")).toBeVisible();
  expect(screen.getByText(/Root session only/)).toHaveTextContent("2 calls with unknown child status");
  expect(screen.getByText(/Last root activity/)).toBeVisible();
  expect(screen.getByText("You can keep waiting or use Stop.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Stop" })).toBeVisible();
  expect(screen.getAllByText(label)).toHaveLength(1);
  expect(useSessionStore.getState().messages[session.id] ?? []).toEqual([]);
  act(() => {
    handleWsMessage({ type: "dispatch_state", session_id: session.id,
      dispatch_state: { ...dispatch, revision: 2, idle_warning: null } });
    applySessionSnapshot(session.id, snapshot);
  });
  expect(screen.queryByText(label)).toBeNull();
  act(() => {
    handleWsMessage({ type: "attempt_started", session_id: session.id, ...request, attempt_id: "second-attempt" });
    handleWsMessage({ type: "dispatch_state", session_id: session.id, dispatch_state: { ...dispatch, revision: 3 } });
  });
  expect(screen.queryByText(label)).toBeNull();
});

it("keeps the queue paused and reports a failed resume", async () => {
  useSessionStore.getState().applyDispatchState(session.id, {
    generation: "service-ui", revision: 1, paused: true, active_request_id: null, active_operation: null, items: [],
  });
  vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ detail: "Turn quota exceeded" }), { status: 429 })));
  setup();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: "Resume processing" })));
  expect(screen.getByRole("alert")).toHaveTextContent("Turn quota exceeded");
  expect(useSessionStore.getState().dispatchStates[session.id].paused).toBe(true);
  expect(screen.getByRole("button", { name: "Resume processing" })).not.toBeDisabled();
  vi.unstubAllGlobals();
});

function renderChat(send?: Parameters<typeof ChatView>[0]["sendMessage"]) {
  const sendMessage = vi.fn(send);
  render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}><ChatView sendMessage={sendMessage} interrupt={vi.fn()}
    answerQuestion={vi.fn()}
    connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} /></VirtuosoMockContext.Provider>);
  return sendMessage;
}

function setup(send?: Parameters<typeof ChatView>[0]["sendMessage"]) {
  const sendMessage = renderChat(send);
  return {
    sendMessage,
    input: screen.getByRole("textbox"),
    send: screen.getByRole("button", { name: "Send message" }),
  };
}

it("keeps the draft and explains why it cannot send without secure randomness", async () => {
  vi.stubGlobal("crypto", undefined);
  try {
    const { input, send, sendMessage } = setup();
    fireEvent.change(input, { target: { value: "Keep this input" } });
    await act(async () => fireEvent.click(send));
    expect(screen.getByRole("alert")).toHaveTextContent(/secure randomness/i);
    expect(input).toHaveValue("Keep this input");
    expect(sendMessage).not.toHaveBeenCalled();
  } finally {
    vi.unstubAllGlobals();
  }
});

it("preserves a new selection made immediately after slash completion", () => {
  const frames: FrameRequestCallback[] = [];
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => frames.push(callback));
  try {
    const { input } = setup();
    const field = input as HTMLTextAreaElement;
    act(() => frames.splice(0).forEach((callback) => callback(0)));
    fireEvent.change(input, { target: { value: "/rem" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(field.value).toBe("/remember ");
    expect(field.selectionStart).toBe(field.value.length);
    field.setSelectionRange(0, field.value.length);
    act(() => frames.splice(0).forEach((callback) => callback(0)));
    expect(field.selectionStart).toBe(0);
    expect(field.selectionEnd).toBe(field.value.length);
    fireEvent.change(input, { target: { value: "/re" } });
    expect(screen.getByRole("listbox", { name: "Slash commands" })).toBeVisible();
  } finally {
    vi.unstubAllGlobals();
  }
});

it("submits and restores rejected drafts with secure bytes when randomUUID is absent", async () => {
  vi.stubGlobal("crypto", { getRandomValues: globalThis.crypto.getRandomValues.bind(globalThis.crypto) });
  try {
    const sendMessage = vi.fn(async () => ({ accepted: false, message: "Session not found" }));
    render(<ChatView sendMessage={sendMessage} interrupt={vi.fn()}
      answerQuestion={vi.fn()} connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "retained draft" } });
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Send message" })));
    expect(sendMessage).toHaveBeenCalledOnce();
    fireEvent.click(screen.getByRole("button", { name: "Restore draft" }));
    expect(screen.getByRole("textbox")).toHaveValue("retained draft");
  } finally {
    vi.unstubAllGlobals();
  }
});

it("keeps a rejected Wiki draft and protects subsequent editing during restoration", async () => {
  let finish!: (reply: { accepted: boolean; message: string }) => void;
  const sendMessage = vi.fn(() => new Promise<{ accepted: boolean; message: string }>((resolve) => { finish = resolve; }));
  render(<ChatView sendMessage={sendMessage} interrupt={vi.fn()}
    answerQuestion={vi.fn()} connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />);
  const input = screen.getByRole("textbox");
  fireEvent.change(input, { target: { value: "  /wiki maintain Library/a.md  " } });
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  fireEvent.change(input, { target: { value: "new draft" } });
  await act(async () => finish({ accepted: false, message: "Conversation is closed" }));
  expect(input).toHaveValue("new draft");
  expect(screen.getByRole("alert")).toHaveTextContent("Conversation is closed");
  expect(screen.getByRole("button", { name: "Restore draft" })).toBeDisabled();
  fireEvent.change(input, { target: { value: "" } });
  fireEvent.click(screen.getByRole("button", { name: "Restore draft" }));
  expect(input).toHaveValue("  /wiki maintain Library/a.md  ");
  expect(screen.queryByRole("button", { name: "Use local Wiki for this message" })).not.toBeInTheDocument();
  expect(sendMessage).toHaveBeenCalledTimes(1);
});

it("retains a service-not-ready draft for explicit retry without treating it as unknown", async () => {
  const sendMessage = vi.fn(async () => ({ accepted: false, code: "service_not_ready", message: "Service input admission is not ready (initializing)." }));
  const { input, send } = setup(sendMessage);
  fireEvent.change(input, { target: { value: "Wait for recovery 中文" } });
  await act(async () => fireEvent.click(send));
  fireEvent.click(screen.getByRole("button", { name: "Restore draft" }));
  expect(input).toHaveValue("Wait for recovery 中文");
  expect(sendMessage).toHaveBeenCalledOnce();
});

it("retains an unconfirmed draft after a missing receipt and confirms the original identity without resending", async () => {
  useSessionStore.setState({ token: "confirmation-account" });
  let reads = 0;
  let capturedId = "";
  const request = vi.fn(async (url: string) => {
    if (url.includes("/submission?client_id=")) {
      expect(url).toBe(`${window.location.origin}/api/sessions/${session.id}/submission?client_id=${capturedId}`);
      reads += 1;
      if (reads === 1) return Response.json({ detail: "Submission not found" }, { status: 404 });
      return Response.json({ session_id: session.id, client_request_id: capturedId, request_id: "original-request",
        accepted: true, operation: "message", execution: { state: "running", state_version: 1, execution_owner_request_id: "original-request",
          delivery_state: "none", recoverable_input: false } });
    }
    if (url.includes("/wiki-jobs")) return Response.json([]);
    return Response.json({ items: [], next_cursor: null });
  });
  vi.stubGlobal("fetch", request);
  try {
    const { input, send, sendMessage } = setup(async (_s, _c, _a, _w, id) => {
      capturedId = id ?? "";
      return { accepted: false, state: "unknown", clientRequestId: capturedId, message: "Admission unconfirmed" };
    });
    fireEvent.change(input, { target: { value: "Keep the original input" } });
    await act(async () => fireEvent.click(send));
    const statusUrl = `${window.location.origin}/api/sessions/${session.id}/submission?client_id=${capturedId}`;
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Retry admission confirmation" })));
    expect(request).toHaveBeenCalledWith(statusUrl, {
      method: "GET", headers: { Authorization: "Bearer confirmation-account" },
      signal: expect.any(AbortSignal),
    });
    expect(screen.queryByRole("button", { name: "Restore draft" })).toBeNull();
    expect(screen.getByText("Keep the original input")).toBeInTheDocument();
    expect(screen.getByText(/No receipt found/i)).toBeInTheDocument();
    expect(sendMessage).toHaveBeenCalledTimes(1);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Retry admission confirmation" })));
    expect(reads).toBe(2);
    expect(sendMessage).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("button", { name: "Retry admission confirmation" })).not.toBeInTheDocument();
    expect(screen.queryByText("Keep the original input")).not.toBeInTheDocument();
  } finally {
    vi.unstubAllGlobals();
  }
});

it("keeps an unknown execution through a failed status read and restores only a confirmed withdrawn input", async () => {
  useSessionStore.setState({ token: "confirmation-account" });
  useSessionStore.setState({ sessions: [session] });
  let reads = 0;
  let capturedId = "";
  const request = vi.fn(async (url: string) => {
    if (url.includes("/submission?client_id=")) {
      expect(url).toBe(`${window.location.origin}/api/sessions/${session.id}/submission?client_id=${capturedId}`);
      reads += 1;
      if (reads === 2) throw new TypeError("Network unavailable");
      const unknown = reads === 1;
      return Response.json({ session_id: session.id, client_request_id: capturedId, request_id: "original-request",
        accepted: true, operation: "message", message: unknown ? "Execution outcome remains unknown" : "Withdrawn before execution; input can be restored",
        execution: { state: unknown ? "unknown" : "withdrawn", state_version: reads,
          execution_owner_request_id: "original-request", delivery_state: "none", recoverable_input: !unknown } });
    }
    if (url.includes("/wiki-jobs")) return Response.json([]);
    return Response.json({ items: [], next_cursor: null });
  });
  vi.stubGlobal("fetch", request);
  try {
    let submissions = 0;
    const { input, send, sendMessage } = setup(async (_s, _c, _a, _w, id) => {
      if (++submissions === 1) {
        capturedId = id ?? "";
        return { accepted: false, state: "unknown", clientRequestId: capturedId, message: "Admission unconfirmed" };
      }
      return { accepted: true };
    });
    fireEvent.change(input, { target: { value: "Review before retrying" } });
    await act(async () => fireEvent.click(send));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Retry admission confirmation" })));
    expect(screen.getByText("Execution outcome remains unknown")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Restore draft" })).toBeNull();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Retry admission confirmation" })));
    expect(screen.getByText(/Network unavailable/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Restore draft" })).toBeNull();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Retry admission confirmation" })));
    expect(reads).toBe(3);
    expect(sendMessage).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Withdrawn before execution; input can be restored")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry admission confirmation" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Restore draft" }));
    expect(input).toHaveValue("Review before retrying");
    expect(sendMessage).toHaveBeenCalledTimes(1);
    fireEvent.change(input, { target: { value: "Reviewed recovery input" } });
    await act(async () => fireEvent.click(send));
    expect(sendMessage).toHaveBeenLastCalledWith(session.id, "Reviewed recovery input", undefined, undefined, expect.any(String), capturedId, session.backend);
  } finally {
    vi.unstubAllGlobals();
  }
});

it("can read admission status while the WebSocket is disconnected", async () => {
  useSessionStore.setState({ token: "confirmation-account" });
  let capturedId = "";
  const request = vi.fn(async (url: string) => {
    if (url.includes("/submission?client_id=")) {
      return Response.json({ session_id: session.id, client_request_id: capturedId, request_id: "original-request",
        accepted: true, operation: "message", execution: { state: "done", state_version: 2, execution_owner_request_id: "original-request",
          delivery_state: "confirmed", recoverable_input: false } });
    }
    if (url.includes("/wiki-jobs")) return Response.json([]);
    return Response.json({ items: [], next_cursor: null });
  });
  vi.stubGlobal("fetch", request);
  try {
    const sendMessage = vi.fn(async (_s: string, _c: string, _a?: string[], _w?: unknown, id?: string) => {
      capturedId = id ?? "";
      return { accepted: false, state: "unknown" as const, clientRequestId: capturedId, message: "Admission unconfirmed" };
    });
    const props = { sendMessage, interrupt: vi.fn(), answerQuestion: vi.fn(), onToggleSidebar: vi.fn(), onOpenSchedules: vi.fn() };
    const view = render(<ChatView {...props} connected />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "Retain this input" } });
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Send message" })));
    const statusUrl = `${window.location.origin}/api/sessions/${session.id}/submission?client_id=${capturedId}`;
    view.rerender(<ChatView {...props} connected={false} />);
    expect(screen.getByRole("button", { name: "Retry admission confirmation" })).not.toBeDisabled();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Retry admission confirmation" })));
    expect(request).toHaveBeenCalledWith(statusUrl, {
      method: "GET", headers: { Authorization: "Bearer confirmation-account" },
      signal: expect.any(AbortSignal),
    });
    expect(sendMessage).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Retain this input")).not.toBeInTheDocument();
  } finally {
    vi.unstubAllGlobals();
  }
});

it("keeps a withdrawn receipt read-only when the server does not allow input recovery", async () => {
  useSessionStore.setState({ token: "confirmation-account" });
  let capturedId = "";
  const request = vi.fn(async (url: string) => {
    if (url.includes("/submission?client_id=")) {
      return Response.json({ session_id: session.id, client_request_id: capturedId, request_id: "original-request",
        accepted: true, operation: "message", message: "This historical receipt is read-only",
        execution: { state: "withdrawn", state_version: 2, execution_owner_request_id: "original-request",
          delivery_state: "none", recoverable_input: false } });
    }
    if (url.includes("/wiki-jobs")) return Response.json([]);
    return Response.json({ items: [], next_cursor: null });
  });
  vi.stubGlobal("fetch", request);
  try {
    const { input, send, sendMessage } = setup(async (_s, _c, _a, _w, id) => {
      capturedId = id ?? "";
      return { accepted: false, state: "unknown", clientRequestId: capturedId, message: "Admission unconfirmed" };
    });
    fireEvent.change(input, { target: { value: "Retain the read-only input" } });
    await act(async () => fireEvent.click(send));
    const statusUrl = `${window.location.origin}/api/sessions/${session.id}/submission?client_id=${capturedId}`;
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Retry admission confirmation" })));
    expect(screen.getByText("This historical receipt is read-only")).toBeInTheDocument();
    expect(screen.getByText("Retain the read-only input")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Restore draft" })).toBeNull();
    expect(screen.getByRole("button", { name: "Discard saved draft" })).toBeInTheDocument();
    expect(input).toHaveValue("");
    expect(screen.queryByRole("button", { name: "Retry admission confirmation" })).not.toBeInTheDocument();
    expect(request.mock.calls.filter(([url]) => url === statusUrl)).toHaveLength(1);
    expect(sendMessage).toHaveBeenCalledTimes(1);
  } finally {
    vi.unstubAllGlobals();
  }
});

describe("shared Wiki without a composer switch", () => {
  it("explains the current action without sending an empty or edited draft", () => {
    const { input, send, sendMessage } = setup();
    const details = screen.getByRole("button", { name: "Send action details" });
    expect(input).toHaveAttribute("placeholder", "Send a message…");
    expect(send).toBeDisabled();
    act(() => details.focus());
    expect(screen.getByRole("tooltip")).toHaveTextContent("Send message");
    fireEvent.keyDown(details, { key: "Escape" });
    expect(screen.queryByRole("tooltip")).toBeNull();
    act(() => {
      input.focus();
      useSessionStore.setState({ sessions: [{ ...session, backend: "antigravity-cli", status: "running" }] });
      handleWsMessage({ type: "dispatch_state", session_id: session.id, dispatch_state: {
        generation: "service", revision: 1, active_request_id: "original", active_operation: "message",
        items: [], paused: false,
      } });
    });
    expect(send).toHaveAccessibleName("Queue message");
    expect(send).toBeDisabled();
    expect(send).toHaveAttribute("title", "Queue message");
    expect(screen.queryByText("Queue behind earlier work.")).toBeNull();
    act(() => details.focus());
    expect(screen.getByRole("tooltip")).toHaveTextContent(/^Queue message$/);
    act(() => input.focus());
    const draft = "  same draft\n  second line";
    fireEvent.change(input, { target: { value: draft } });
    expect(send).toBeEnabled();
    expect(screen.queryByRole("tooltip")).toBeNull();
    fireEvent.click(details);
    expect(screen.getByRole("tooltip")).toHaveTextContent(/^Queue message$/);
    expect(input).toHaveValue(draft);
    expect(sendMessage).not.toHaveBeenCalled();
  });

  it("explains active compaction on legacy snapshots until a newer dispatch decision arrives", () => {
    const { input, send, sendMessage } = setup();
    const legacy = { generation: "service", revision: 1, active_request_id: "compact-original",
      active_operation: "compact", paused: false, items: [] };
    act(() => {
      useSessionStore.setState({ sessions: [{ ...session, status: "running" }] });
      handleWsMessage({ type: "dispatch_state", session_id: session.id, dispatch_state: legacy });
    });
    expect(screen.getByText("Compacting native context…")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
    expect(input.getAttribute("placeholder")).not.toContain("Esc");
    expect(send).toHaveAccessibleName("Queue message");
    expect(send).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Send action details" }));
    expect(screen.getByRole("tooltip")).toHaveTextContent("Queue until compaction finishes.");
    expect(send).toHaveAttribute("title", "Queue until compaction finishes.");
    act(() => {
      handleWsMessage({ type: "dispatch_state", session_id: session.id,
        dispatch_state: { ...legacy, revision: 2, input_action: "retiring" } });
      handleWsMessage({ type: "dispatch_state", session_id: session.id, dispatch_state: legacy });
    });
    expect(screen.getByRole("tooltip")).toHaveTextContent("Queue until the current turn finishes.");
    expect(send).toHaveAttribute("title", "Queue until the current turn finishes.");
    expect(sendMessage).not.toHaveBeenCalled();
  });

  it("updates the queue reason without changing the action or replacing a newer draft", () => {
    const { input, send, sendMessage } = setup();
    const queued = { generation: "service", revision: 2, active_request_id: "original",
      active_operation: "message", items: [], paused: false, input_action: "queued",
      input_reason: "earlier_background" } as const;
    const emit = (dispatch_state: object) => handleWsMessage({ type: "dispatch_state", session_id: session.id, dispatch_state });
    act(() => emit(queued));
    expect(send).toHaveAttribute("title", "Queue behind an earlier background result.");
    fireEvent.change(input, { target: { value: "New edit" } });
    act(() => send.focus());
    act(() => {
      emit({ ...queued, revision: 3, input_reason: "earlier_compact" });
      emit(queued);
    });
    expect(send).toHaveAccessibleName("Queue message");
    expect(screen.getByRole("tooltip")).toHaveTextContent("Queue behind pending compaction.");
    expect(send).toHaveAccessibleDescription("Queue behind pending compaction.");
    act(() => emit({ ...queued, revision: 4, input_reason: undefined }));
    expect(send).toHaveAttribute("title", "Queue behind earlier work.");
    expect(input).toHaveValue("New edit");
    expect(sendMessage).not.toHaveBeenCalled();
  });

  it("follows the latest dispatch decision and only overlays draft restrictions", () => {
    const { input, send, sendMessage } = setup();
    const glyph = () => send.querySelector("svg")!.innerHTML;
    const normal = glyph();
    const snapshot = { generation: "service", revision: 4, active_request_id: "original",
      stop_target: { kind: "request", request_id: "original", attempt_id: "first-attempt", revision: 3 },
      active_operation: "message", items: [], paused: true, input_action: "steer" } as const;
    act(() => {
      useSessionStore.setState({ sessions: [{ ...session, status: "running", can_steer: false }] });
      handleWsMessage({ type: "dispatch_state", session_id: session.id, dispatch_state: { ...snapshot, items: [] } });
    });
    const readStart = useSessionStore.getState();
    expect(input).toHaveAttribute("placeholder", "Send to the running turn…");
    expect(send).toHaveAccessibleName("Send to running turn");
    expect(send).toHaveAttribute("title", "Send to the running turn");
    const steering = glyph();
    expect(steering).not.toBe(normal);
    expect(screen.queryByText("Send to the running turn")).toBeNull();
    expect(screen.queryByText(/Your next message takes priority/)).toBeNull();
    fireEvent.change(input, { target: { value: "/MODEL settings" } });
    expect(screen.getByRole("button", { name: "Open model settings" })).toHaveAttribute("title", "Open model settings");
    for (const { message, mode, verifyPath } of commandCases) {
      fireEvent.change(input, { target: { value: message } });
      if (mode === "rewrite" && !verifyPath) {
        expect(send).toHaveAttribute("title", expect.stringMatching(/first line/));
        continue;
      }
      expect(screen.getByRole("button", { name: mode === "maintain" || mode === "rewrite" ? "Queue message" : "Send to running turn" })).toBeVisible();
      expect(screen.queryByText("Queue as a separate Wiki request.")).toBeNull();
    }
    const draft = "  Keep this text";
    fireEvent.change(input, { target: { value: draft } });
    act(() => send.focus());
    expect(screen.getByRole("tooltip")).toHaveTextContent("Send to the running turn");
    for (const [revision, input_action, reason] of [
      [5, "configuration_changed", /running configuration changed/i],
      [6, "steer_pending_limit", /eight/i], [7, "steer_retention_limit", /256/],
    ] as const) {
      act(() => handleWsMessage({ type: "dispatch_state", session_id: session.id,
        dispatch_state: { ...snapshot, items: [], revision, input_action } }));
      expect(screen.getByRole("button", { name: "Queue message" })).toHaveAttribute("title", expect.stringMatching(reason));
      expect(screen.getByRole("tooltip")).toHaveTextContent(reason);
      expect(send).toHaveAccessibleDescription(reason);
      expect(new Set([normal, steering, glyph()]).size).toBe(3);
    }
    act(() => {
      handleWsMessage({ type: "status", session_id: session.id, status: "running",
        generation: "service", revision: 4, can_steer: true, input_action: "steer" });
      applySessionSnapshot(session.id, { status: "running", messages: [], dispatch_state: snapshot,
        active_attempt: { request_id: "original", attempt_id: "first-attempt" } }, readStart);
    });
    expect(screen.getByRole("button", { name: "Queue message" }).title).toMatch(/256/);
    expect(screen.getByRole("tooltip")).toHaveTextContent(/256/);
    expect(input).toHaveValue(draft);
    act(() => input.focus());
    expect(screen.queryByText(/256 inputs/)).toBeNull();
    fireEvent.change(input, { target: { value: "" } });
    expect(input).toHaveAttribute("placeholder", "Send to queue, or press Esc to interrupt…");
    expect(send).toBeDisabled();
    expect(sendMessage).not.toHaveBeenCalled();
    act(() => handleWsMessage({ type: "dispatch_state", session_id: session.id, dispatch_state: {
      ...snapshot, revision: 8, input_action: "queued", active_request_id: null, active_operation: null, stop_target: null,
      items: [{ request_id: "earlier", operation: "message", source: "human", summary: "Earlier", priority: true }],
    } }));
    expect(screen.queryByText(/Your next message takes priority/)).toBeNull();
    expect(screen.getByRole("button", { name: "Queue message" }).title).toMatch(/behind earlier work/);
    expect(input).toHaveAttribute("placeholder", "Send to queue…");
  });

  it("shows why a steering input was queued under its original request", () => {
    setup();
    act(() => useSessionStore.setState({
      dispatchStates: { [session.id]: { generation: "service", revision: 1, paused: false,
        active_request_id: "opening", active_operation: "message", items: [{
          request_id: "correction", operation: "message", source: "human", summary: "Original correction",
          priority: false, reason_code: "steer_retention_limit",
        }] } },
    }));
    const queue = screen.getByLabelText("Queued messages");
    expect(queue).toHaveTextContent("Original correction");
    expect(queue).toHaveTextContent("The running turn reached its steering limit.");
  });

  it.each([
    ["codex", "pending"],
    ["codex", "running"],
    ["claude-code", "pending"],
    ["claude-code", "running"],
  ] as const)("labels ordinary %s input during %s compact as queued", (backend, phase) => {
    const { input, sendMessage } = setup();
    act(() => useSessionStore.setState({ sessions: [{ ...session, backend, status: "running", can_steer: true, can_compact: true }],
      dispatchStates: { [session.id]: { generation: "compact-service", revision: 1, paused: false,
        active_request_id: phase === "running" ? "compact-original" : "message-current",
        active_operation: phase === "running" ? "compact" : "message", items: phase === "running" ? [] : [{
          request_id: "compact-original", operation: "compact", source: "human", summary: "/compact", priority: false,
        }] } } }));
    fireEvent.change(input, { target: { value: "Continue later" } });
    expect(screen.getByText(phase === "running" ? "Compacting native context…" : "Waiting to compact after current work")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Send to running turn" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Queue message" }));
    expect(sendMessage).toHaveBeenCalledExactlyOnceWith(session.id, "Continue later", undefined, undefined, expect.any(String), undefined, backend);
  });

  it.each(["unchanged", "edited", "switched", "returned", "account"])("submits exact compact and protects the %s draft", async (change) => {
    let finish!: (response: Response) => void;
    const fetch = vi.fn((_url: string, init?: RequestInit) => init?.method === "POST"
      ? new Promise<Response>((resolve) => { finish = resolve; }) : Promise.resolve(Response.json({ items: [] })));
    vi.stubGlobal("fetch", fetch);
    try {
      const { input, send, sendMessage } = setup();
      fireEvent.change(input, { target: { value: "  /compact  " } });
      fireEvent.click(send);
      expect(sendMessage).not.toHaveBeenCalled();
      await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
      const [url, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
      expect(url).toContain(`/api/sessions/${session.id}/submissions`);
      expect(JSON.parse(init.body as string)).toEqual({ client_request_id: expect.any(String),
        expected_backend: session.backend, operation: { kind: "compact" } });
      expect(input).toHaveValue("  /compact  ");
      if (change === "edited") fireEvent.change(input, { target: { value: "My next question" } });
      if (change === "switched" || change === "returned") {
        act(() => useSessionStore.setState({ sessions: [session, { ...session, id: "other" }], activeSessionId: "other" }));
        if (change === "returned") act(() => useSessionStore.setState({ activeSessionId: session.id }));
      }
      if (change === "account") {
        act(() => useSessionStore.getState().setToken("new-account"));
        act(() => useSessionStore.setState({ sessions: [session], activeSessionId: session.id }));
        fireEvent.change(screen.getByRole("textbox"), { target: { value: "New account draft" } });
      }
      await act(async () => finish(Response.json({ accepted: true, operation: "compact", request_id: "native-compact",
        session_id: session.id, client_request_id: JSON.parse(String(init.body)).client_request_id })));
      expect(screen.getByRole("textbox")).toHaveValue(change === "unchanged" ? "" : change === "edited" ? "My next question" :
        change === "account" ? "New account draft" : "  /compact  ");
    } finally { vi.unstubAllGlobals(); }
  });

  it("only confirms a lost compact receipt with GET and never posts again", async () => {
    const requests: { url: string; init?: RequestInit }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      requests.push({ url, init });
      if (init?.method === "POST") throw new Error("Receipt lost");
      return Response.json({ accepted: true, session_id: session.id, client_request_id: new URL(url).searchParams.get("client_id"), operation: "compact", request_id: "original" });
    }));
    try {
      const { input, send, sendMessage } = setup();
      fireEvent.change(input, { target: { value: "/compact" } });
      fireEvent.click(send);
      await waitFor(() => expect(input).toHaveValue(""));
      expect(sendMessage).not.toHaveBeenCalled();
      expect(requests.map(({ init }) => init?.method)).toEqual(["POST", "GET"]);
      expect(requests[1].url).toBe(`${window.location.origin}/api/sessions/${session.id}/submission?client_id=` + JSON.parse(requests[0].init?.body as string).client_request_id);
    } finally { vi.unstubAllGlobals(); }
  });

  it.each(["mismatched POST", "lost POST"])("keeps a compact draft after a %s and a mismatched confirmation", async (first) => {
    const requests: { url: string; init?: RequestInit }[] = [];
    let confirmed = false;
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      requests.push({ url, init });
      const posting = init?.method === "POST";
      if (posting && first === "lost POST") throw new TypeError("Receipt lost");
      return Response.json({
        accepted: true, operation: "compact", request_id: "persisted-request",
        session_id: posting || confirmed ? session.id : "some-other-session",
        client_request_id: posting ? "some-other-client" : new URL(url).searchParams.get("client_id"),
        execution: { state: "pending", state_version: 1, delivery_state: "none",
          execution_owner_request_id: "persisted-request", recoverable_input: false },
      });
    }));
    try {
      const { input, send } = setup();
      fireEvent.change(input, { target: { value: "/compact" } });
      fireEvent.click(send);
      const confirm = await screen.findByRole("button", { name: "Retry admission confirmation" });
      expect(input).toHaveValue("/compact");
      const original = JSON.parse(requests[0].init?.body as string).client_request_id;
      expect(requests[1].url).toBe(`${window.location.origin}/api/sessions/${session.id}/submission?client_id=` + original);
      confirmed = true;
      fireEvent.click(confirm);
      await waitFor(() => expect(input).toHaveValue(""));
      expect(requests.map(({ init }) => init?.method)).toEqual(["POST", "GET", "GET"]);
      expect(requests[2].url).toBe(requests[1].url);
    } finally { vi.unstubAllGlobals(); }
  });

  it.each(["post", "body", "get"])("bounds a hanging compact %s and keeps the original confirmation identity", async (phase) => {
    vi.useFakeTimers();
    const requests: { url: string; init?: RequestInit }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      requests.push({ url, init });
      if (init?.method === "POST") {
        if (phase === "post") return await new Promise<Response>(() => {});
        if (phase === "body") return new Response(new ReadableStream());
        throw new Error("Receipt lost");
      }
      return phase === "get" ? await new Promise<Response>(() => {}) : Response.json({ accepted: true, session_id: session.id,
        client_request_id: new URL(url).searchParams.get("client_id"), operation: "compact" });
    }));
    try {
      const { input, send, sendMessage } = setup();
      fireEvent.change(input, { target: { value: "/compact" } });
      fireEvent.click(send);
      await act(async () => { await vi.advanceTimersByTimeAsync(30_001); });
      expect(requests.map(({ init }) => init?.method)).toEqual(["POST", "GET"]);
      const original = JSON.parse(requests[0].init?.body as string).client_request_id;
      expect(requests[1].url).toBe(`${window.location.origin}/api/sessions/${session.id}/submission?client_id=` + original);
      expect(sendMessage).not.toHaveBeenCalled();
      if (phase === "get") {
        expect(input).toHaveValue("/compact");
        expect(screen.getByRole("button", { name: "Retry admission confirmation" })).toBeVisible();
        fireEvent.click(screen.getByRole("button", { name: "Retry admission confirmation" }));
        await act(async () => { await vi.advanceTimersByTimeAsync(30_001); });
        expect(screen.getByRole("button", { name: "Retry admission confirmation" })).not.toBeDisabled();
        expect(requests[2].url).toBe(requests[1].url);
        expect(requests.map(({ init }) => init?.method)).toEqual(["POST", "GET", "GET"]);
        act(() => useSessionStore.setState({ sessions: [session, { ...session, id: "other" }], activeSessionId: "other" }));
        fireEvent.click(screen.getByRole("button", { name: "Send message" }));
        expect(requests.filter(({ init }) => init?.method === "POST")).toHaveLength(2);
      } else expect(input).toHaveValue("");
    } finally { vi.useRealTimers(); vi.unstubAllGlobals(); }
  });

  it.each(["session", "account"])("ends a hanging compact observer when the %s changes and allows the new view's request", async (change) => {
    vi.useFakeTimers();
    const requests: RequestInit[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      requests.push(init!);
      return requests.length === 1 ? await new Promise<Response>(() => {}) : Response.json({ accepted: true, operation: "compact",
        session_id: url.split("/").at(-2), client_request_id: JSON.parse(String(init!.body)).client_request_id });
    }));
    try {
      const { input, send } = setup();
      fireEvent.change(input, { target: { value: "/compact" } });
      fireEvent.click(send);
      if (change === "account") act(() => useSessionStore.getState().setToken("new-owner"));
      const nextSession = { ...session, id: change === "session" ? "other-session" : session.id };
      act(() => useSessionStore.setState({ sessions: [session, nextSession], activeSessionId: nextSession.id }));
      expect(requests[0].signal?.aborted).toBe(true);
      const nextInput = screen.getByRole("textbox");
      fireEvent.change(nextInput, { target: { value: "/compact" } });
      expect(nextInput).toHaveValue("/compact");
      expect(screen.getByRole("button", { name: "Send message" })).not.toBeDisabled();
      fireEvent.click(screen.getByRole("button", { name: "Send message" }));
      await act(async () => { await vi.advanceTimersByTimeAsync(1); });
      expect(requests.filter((init) => init.method === "POST")).toHaveLength(2);
      expect(nextInput).toHaveValue("");
    } finally { vi.useRealTimers(); vi.unstubAllGlobals(); }
  });

  it("keeps an unconfirmed compact command and checks the original ID on explicit confirmation", async () => {
    let confirmed = false;
    const requests: { url: string; init?: RequestInit }[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      requests.push({ url, init });
      if (init?.method === "POST") throw new Error("Receipt lost");
      return confirmed ? Response.json({ accepted: true, session_id: session.id, client_request_id: new URL(url).searchParams.get("client_id"),
        operation: "compact", request_id: "original" }) : new Response("Missing", { status: 404 });
    }));
    try {
      const { input, send, sendMessage } = setup();
      fireEvent.change(input, { target: { value: "/compact" } });
      fireEvent.click(send);
      const confirm = await screen.findByRole("button", { name: "Retry admission confirmation" });
      expect(input).toHaveValue("/compact");
      fireEvent.click(send);
      expect(requests.filter(({ init }) => init?.method === "POST")).toHaveLength(1);
      confirmed = true;
      fireEvent.click(confirm);
      await waitFor(() => expect(input).toHaveValue(""));
      expect(requests.map(({ init }) => init?.method)).toEqual(["POST", "GET", "GET"]);
      expect(sendMessage).not.toHaveBeenCalled();
    } finally { vi.unstubAllGlobals(); }
  });

  it("shows compact usage for arguments and treats a prose mention as a message", () => {
    const { input, send, sendMessage } = setup();
    fireEvent.change(input, { target: { value: "/compact custom summary" } });
    fireEvent.click(send);
    expect(screen.getByRole("alert")).toHaveTextContent("Usage: /compact (no arguments).");
    expect(input).toHaveValue("/compact custom summary");
    expect(sendMessage).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { value: "What does /compact do?" } });
    fireEvent.click(send);
    expect(sendMessage).toHaveBeenCalledWith(session.id, "What does /compact do?", undefined, undefined, expect.any(String), undefined, session.backend);
  });

  it.each(commandCases.filter(c => c.verifyPath))(
    "keeps the draft until the server confirms a possible literal path: $message", async ({ message, mode }) => {
      let reply!: (value: { accepted: boolean; message: string }) => void;
      const { input, send } = setup(() => new Promise<{ accepted: boolean; message: string }>(resolve => { reply = resolve; }));
      fireEvent.change(input, { target: { value: message } });
      fireEvent.click(send);
      const original = message.replaceAll("\r\n", "\n");
      expect(input).toHaveValue(original);
      const accepted = mode === "maintain";
      await act(async () => reply({ accepted, message: accepted ? "" : "Use the first line" }));
      expect(input).toHaveValue(accepted ? "" : original);
      if (!accepted) expect(screen.getByRole("alert")).toHaveTextContent(/first line/);
    },
  );

  it.each(commandCases.filter(c => c.mode === "rewrite" && !c.verifyPath))(
    "keeps split Wiki commands in the editor before submission: $message", ({ message }) => {
      const { input, send, sendMessage } = setup();
      fireEvent.change(input, { target: { value: message } });
      fireEvent.click(send);
      expect(sendMessage).not.toHaveBeenCalled();
      expect(input).toHaveValue(message.replaceAll("\r\n", "\n"));
      expect(screen.getByRole("alert")).toHaveTextContent(/first line/);
    },
  );

  it.each(["请结合共享知识解释这个问题", ...commandCases.filter(c => c.mode !== "rewrite" && !c.verifyPath).map(({ message }) => message)])(
    "sends the original request without an implicit Wiki mode: %s", (message) => {
      const { input, send, sendMessage } = setup();
      expect(screen.queryByRole("button", { name: "Use local Wiki for this message" })).not.toBeInTheDocument();
      fireEvent.change(input, { target: { value: message } });
      fireEvent.click(send);
      expect(sendMessage).toHaveBeenLastCalledWith(session.id, message.trim().replaceAll("\r\n", "\n"), undefined, undefined, expect.any(String), undefined, session.backend);
      expect(input).toHaveValue("");
    },
  );

  it.each(["普通查询", "/wiki 查询资料", "/wiki maintain Library/a.md"])(
    "keeps an unsent draft across conversation switches: %s", (message) => {
      const { input, send, sendMessage } = setup();
      fireEvent.change(input, { target: { value: message } });
      act(() => useSessionStore.setState({
        activeSessionId: "other-session",
        sessions: [session, { ...session, id: "other-session" }],
      }));
      expect(input).toHaveValue(message);
      fireEvent.click(send);
      expect(sendMessage).toHaveBeenLastCalledWith("other-session", message, undefined, undefined, expect.any(String), undefined, session.backend);
    },
  );

  it("does not send an empty request", () => {
    const { input, sendMessage } = setup();
    fireEvent.keyDown(input, { key: "Enter" });
    expect(sendMessage).not.toHaveBeenCalled();
  });
});

describe("session-owned attachment drafts", () => {
  const other = { ...session, id: "other-session" };
  let uploads: { sessionId: string; finish: (response: Response) => void; file: File }[];

  beforeEach(() => {
    uploads = [];
    vi.stubGlobal("fetch", vi.fn((url: string, options: RequestInit) => new Promise<Response>((finish) => {
      const sessionId = /\/sessions\/([^/]+)\/attachments$/.exec(url)?.[1];
      if (!sessionId) throw new Error(`Unexpected fetch: ${url}`);
      uploads.push({ sessionId, finish, file: (options.body as FormData).get("file") as File });
    })));
  });
  afterEach(() => vi.unstubAllGlobals());

  const pick = () => fireEvent.change(screen.getByTestId("attachment-file-input"), {
    target: { files: [new File(["Required evidence"], "evidence.txt", { type: "text/plain" })] },
  });

  it.each(["selection", "drop", "paste"])("reports over-limit files from %s before sending", (method) => {
    const { input, send } = setup();
    const files = Array.from({ length: 11 }, (_, i) => new File(["x"], `evidence-${i}.txt`));
    if (method === "selection") fireEvent.change(screen.getByTestId("attachment-file-input"), { target: { files } });
    if (method === "drop") fireEvent.drop(input, { dataTransfer: { files } });
    if (method === "paste") fireEvent.paste(input, { clipboardData: { files } });
    expect(uploads).toHaveLength(10);
    expect(send).toBeDisabled();
    expect(screen.getByRole("alert")).toHaveTextContent("evidence-10.txt: At most 10 attachments per message");
    fireEvent.click(screen.getByRole("button", { name: "Continue with attached files" }));
    expect(screen.queryByText("These files were not attached:")).toBeNull();
  });
  const switchTo = (id: string) => act(() => useSessionStore.setState({
    sessions: [session, other], activeSessionId: id,
  }));
  const complete = (index: number, id: string) => act(async () => uploads[index].finish(new Response(JSON.stringify({
    id, filename: "evidence.txt", size: 17, mime_type: "text/plain",
  }))));

  it.each(["uploading", "ready"])("compacts without sending or clearing %s attachments", async (phase) => {
    const { input, send, sendMessage } = setup();
    act(() => {
      useSessionStore.setState({ sessions: [{ ...session, status: "running" }] });
      handleWsMessage({ type: "dispatch_state", session_id: session.id, dispatch_state: {
        generation: "service", revision: 4, active_request_id: "original", active_operation: "message",
        items: [], paused: false, input_action: "steer",
      } });
    });
    pick();
    if (phase === "ready") await complete(0, "keep-file");
    const upload = globalThis.fetch;
    const requests: RequestInit[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
      if (String(url).endsWith("/submissions")) {
        requests.push(init!);
        return Response.json({ accepted: true, operation: "compact", session_id: session.id,
          client_request_id: JSON.parse(String(init!.body)).client_request_id });
      }
      return upload(url, init);
    }));
    fireEvent.change(input, { target: { value: "/compact extra" } });
    expect(send).toHaveAttribute("title", "Usage: /compact (no arguments).");
    fireEvent.change(input, { target: { value: "/compact" } });
    expect(send).toHaveAttribute("title", "Queue compaction.");
    expect(screen.queryByText("Queue compaction.")).toBeNull();
    expect(send).not.toBeDisabled();
    fireEvent.click(send);
    await waitFor(() => expect(input).toHaveValue(""));
    expect(sendMessage).not.toHaveBeenCalled();
    expect(JSON.parse(requests[0].body as string).operation).toEqual({ kind: "compact" });
    expect(screen.getByText("evidence.txt")).toBeVisible();
    if (phase === "uploading") await complete(0, "keep-file");
    fireEvent.change(input, { target: { value: "Read preserved file" } });
    expect(send).toHaveAttribute("title", "Queue attachments for a separate turn.");
    expect(screen.queryByText("Queue attachments for a separate turn.")).toBeNull();
    fireEvent.click(send);
    expect(sendMessage).toHaveBeenCalledWith(session.id, "Read preserved file", ["keep-file"], undefined, expect.any(String), undefined, session.backend);
  });

  it("reuploads a ready A file for B and never sends A's id", async () => {
    const { input, send, sendMessage } = setup();
    fireEvent.change(input, { target: { value: "Use the whole input" } });
    pick();
    await complete(0, "A-file");
    switchTo(other.id);
    await waitFor(() => expect(uploads).toHaveLength(2));
    expect(uploads.map((upload) => upload.sessionId)).toEqual([session.id, other.id]);
    expect(send).toBeDisabled();
    fireEvent.click(send);
    expect(sendMessage).not.toHaveBeenCalled();
    await complete(1, "B-file");
    fireEvent.click(send);
    expect(sendMessage).toHaveBeenCalledExactlyOnceWith(other.id, "Use the whole input", ["B-file"], undefined, expect.any(String), undefined, session.backend);
  });

  it("ignores late uploads across A to B to A and removal", async () => {
    const { send, sendMessage } = setup();
    pick();
    switchTo(other.id);
    await waitFor(() => expect(uploads).toHaveLength(2));
    switchTo(session.id);
    await waitFor(() => expect(uploads).toHaveLength(3));
    await complete(0, "old-A");
    await complete(1, "old-B");
    expect(send).toBeDisabled();
    await complete(2, "current-A");
    fireEvent.click(send);
    expect(sendMessage).toHaveBeenCalledExactlyOnceWith(session.id, "", ["current-A"], undefined, expect.any(String), undefined, session.backend);
    pick();
    await waitFor(() => expect(uploads).toHaveLength(4));
    fireEvent.click(screen.getByRole("button", { name: "Remove evidence.txt" }));
    pick();
    await waitFor(() => expect(uploads).toHaveLength(5));
    await complete(3, "removed-file");
    expect(screen.getAllByRole("button", { name: "Remove evidence.txt" })).toHaveLength(1);
    expect(send).toBeDisabled();
    expect(sendMessage).toHaveBeenCalledTimes(1);
    await complete(4, "replacement-file");
    fireEvent.click(send);
    expect(sendMessage).toHaveBeenLastCalledWith(session.id, "", ["replacement-file"], undefined, expect.any(String), undefined, session.backend);
  });

  it("blocks partial sending after upload failure and retries the same file", async () => {
    const { input, send, sendMessage } = setup();
    fireEvent.change(input, { target: { value: "Required file" } });
    pick();
    await act(async () => uploads[0].finish(new Response("Upload rejected", { status: 400 })));
    expect(send).toBeDisabled();
    fireEvent.click(send);
    expect(sendMessage).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Retry evidence.txt" }));
    await waitFor(() => expect(uploads).toHaveLength(2));
    expect(uploads[1].file.name).toBe(uploads[0].file.name);
    await complete(1, "retried");
    fireEvent.click(send);
    expect(sendMessage).toHaveBeenCalledExactlyOnceWith(session.id, "Required file", ["retried"], undefined, expect.any(String), undefined, session.backend);
  });

  it("restores a refused draft by reuploading even in its original session", async () => {
    const { input, send } = setup(async () => ({ accepted: false, message: "attachment_unavailable" }));
    fireEvent.change(input, { target: { value: "Retain all input" } });
    pick();
    await complete(0, "stale-file");
    await act(async () => fireEvent.click(send));
    fireEvent.click(screen.getByRole("button", { name: "Restore draft" }));
    await waitFor(() => expect(uploads).toHaveLength(2));
    expect(input).toHaveValue("Retain all input");
    expect(send).toBeDisabled();
    await complete(1, "fresh-file");
    expect(send).not.toBeDisabled();
  });

  it("refreshes the engine and preserves text and files rejected by the old engine", async () => {
    useSessionStore.setState({ token: "other-tab-test" });
    useSessionStore.setState({ sessions: [session], dispatchGeneration: "other-tab-service" });
    const upload = globalThis.fetch;
    vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
      if (String(url).endsWith("?view=browser")) {
        return Response.json({ ...session, backend: "claude-code", messages: [], dispatch_state: {
          generation: "other-tab-service", revision: 1, paused: false, active_request_id: null, active_operation: null, items: [],
        } });
      }
      if (String(url).endsWith("/attachments")) return upload(url, init);
      return Response.json({ items: [], next_cursor: null });
    }));
    const { input, send, sendMessage } = setup(async () => ({
      accepted: false, code: "engine_changed", message: "The conversation engine changed.",
    }));
    fireEvent.change(input, { target: { value: "Retain this draft" } });
    pick();
    await complete(0, "initial-file");
    await act(async () => fireEvent.click(send));
    expect(sendMessage).toHaveBeenCalledExactlyOnceWith(session.id, "Retain this draft", ["initial-file"],
      undefined, expect.any(String), undefined, "codex");
    await waitFor(() => expect(useSessionStore.getState().sessions[0]?.backend).toBe("claude-code"));
    fireEvent.click(screen.getByRole("button", { name: "Restore draft" }));
    expect(input).toHaveValue("Retain this draft");
    await waitFor(() => expect(uploads).toHaveLength(2));
    expect(uploads[1].file).toMatchObject({ name: "evidence.txt", size: 17, type: "text/plain" });
    expect(sendMessage).toHaveBeenCalledTimes(1);
    await complete(1, "restored-file");
    expect(send).not.toBeDisabled();
  });

  const queuedFailure = {
    role: "system" as const, type: "result", seq: 7,
    content: { kind: "outcome", operation: "message", request_id: "accepted-files", status: "failed", code: "attachment_unavailable",
      message: "Some attachments are unavailable. Re-upload the files in this conversation.", recovery: {} },
    tool_input: { rejected_input: { content: "Queued complete input", attachment_ids: ["lost-file"] } },
  };
  const rejectedCodes = ["attachment_unavailable", "turn_timeout"];
  const inputFailure = (code: string) => ({ ...queuedFailure, content: { ...queuedFailure.content, code } });
  const recordQueuedFailure = (preview = false, code = "attachment_unavailable") => act(() => useSessionStore.getState().addMessage(session.id, {
    ...inputFailure(code), tool_input: preview ? { rejected_input_preview: true } : queuedFailure.tool_input,
    body_state: preview ? "preview" : undefined,
    detail_ref: preview ? `/api/sessions/${session.id}/messages/7` : undefined,
  }));
  const serveFullFailure = (code: string) => {
    useSessionStore.setState({ token: "restore-original-token" });
    useSessionStore.setState({ sessions: [session, other] });
    const upload = globalThis.fetch;
    vi.stubGlobal("fetch", vi.fn((url: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(String(url), window.location.origin).pathname;
      if (path === `/api/sessions/${session.id}/messages/7`) return Promise.resolve(Response.json(inputFailure(code)));
      if (path.endsWith("/submissions")) return Promise.resolve(Response.json({ items: [], next_cursor: null }));
      if (init?.method === "POST" && path.endsWith("/attachments")) return upload(url, init);
      return Promise.resolve(Response.json([]));
    }));
  };

  it.each([
    ...rejectedCodes.map(code => ({ code, representation: "inline" })), { code: "turn_timeout", representation: "live preview" },
  ])("restores $code $representation using its original File objects", async ({ code, representation }) => {
    const preview = representation === "live preview";
    if (preview) serveFullFailure(code);
    const { input, send, sendMessage } = setup(async () => ({ accepted: true, requestId: "accepted-files" }));
    const browse = screen.queryByRole("button", { name: "Browse loaded content" });
    if (browse) fireEvent.click(browse);
    fireEvent.change(input, { target: { value: "Queued complete input" } });
    pick();
    await complete(0, "lost-file");
    await act(async () => fireEvent.click(send));
    recordQueuedFailure(preview, code);
    if (preview) fireEvent.click(await screen.findByRole("button", { name: "View full message" }));
    fireEvent.click(await screen.findByRole("button", { name: "Restore draft and re-upload files" }));
    await waitFor(() => expect(uploads).toHaveLength(2));
    expect(input).toHaveValue("Queued complete input");
    expect(send).toBeDisabled();
    await complete(1, "replacement-file");
    fireEvent.click(send);
    expect(sendMessage).toHaveBeenLastCalledWith(session.id, "Queued complete input", ["replacement-file"], undefined, expect.any(String), undefined, session.backend);
  });

  it.each(
    ["inline", "expanded"].flatMap(representation => rejectedCodes.map(code => ({ representation, code }))),
  )("requires file reselection when restoring a durable $representation $code after reload", async ({ representation, code }) => {
    if (representation === "expanded") serveFullFailure(code);
    const { input, send, sendMessage } = setup();
    recordQueuedFailure(representation === "expanded", code);
    const browse = screen.queryByRole("button", { name: "Browse loaded content" });
    if (browse) fireEvent.click(browse);
    if (representation === "expanded") fireEvent.click(await screen.findByRole("button", { name: "View full message" }));
    fireEvent.click(await screen.findByRole("button", { name: "Restore draft and re-upload files" }));
    expect(input).toHaveValue("Queued complete input");
    expect(send).toBeDisabled();
    expect(within(input.closest(".chat-input-bar")!).getByRole("alert")).toHaveTextContent("Re-attach 1 file");
    fireEvent.click(send);
    expect(sendMessage).not.toHaveBeenCalled();
    pick();
    await complete(0, "reselected-file");
    fireEvent.click(send);
    expect(sendMessage).toHaveBeenCalledExactlyOnceWith(session.id, "Queued complete input", ["reselected-file"], undefined, expect.any(String), undefined, session.backend);
  });
});

it("restores a server-saved input without sending, then explicitly sends a new recovery request", async () => {
  useSessionStore.setState({ token: "recoverable-input-test" });
  useSessionStore.setState({ sessions: [session] });
  const execution = { state: "withdrawn", state_version: 2, execution_owner_request_id: "old-request", recoverable_input: true };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/submissions")) return Response.json({ items: [{ client_request_id: "old-client", request_id: "old-request", operation: "message", execution,
      preview: "Recover this input", attachment_count: 0 }], next_cursor: null });
    if (url.endsWith("/submission?client_id=old-client")) return Response.json({ session_id: session.id, client_request_id: "old-client", request_id: "old-request", operation: "message",
      accepted: true, execution, input: { kind: "message", content: "Recover this input", attachment_ids: [], attachments: [] } });
    return Response.json([]);
  }));
  const { input, send, sendMessage } = setup(async () => ({ accepted: true }));
  fireEvent.click(await screen.findByRole("button", { name: "Restore to input" }));
  await waitFor(() => expect(input).toHaveValue("Recover this input"));
  expect(sendMessage).not.toHaveBeenCalled();
  fireEvent.change(input, { target: { value: "Reviewed and edited input" } });
  fireEvent.click(send);
  expect(sendMessage).toHaveBeenCalledExactlyOnceWith(session.id, "Reviewed and edited input", undefined, undefined, expect.any(String), "old-client", session.backend);
  vi.unstubAllGlobals();
});

it("retires saved-input previews and reads when another session is selected", async () => {
  const other = { ...session, id: "other-session", name: "Other chat" };
  useSessionStore.setState({ token: "recoverable-input-test", sessions: [session, other], mainView: "chat" });
  const detail = deferred<Response>();
  const otherPage = deferred<Response>();
  const execution = { state: "withdrawn", state_version: 2, execution_owner_request_id: "old-request", recoverable_input: true };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/submission?client_id=old-client")) return detail.promise;
    if (url.endsWith(`/${other.id}/submissions`)) return otherPage.promise;
    if (url.endsWith("/submissions")) return Response.json({ items: [{ client_request_id: "old-client",
      request_id: "old-request", operation: "message", execution, preview: "Original saved input", attachment_count: 0 }] });
    return Response.json([]);
  }));
  try {
    setup();
    fireEvent.click(await screen.findByRole("button", { name: "Review saved input" }));
    act(() => useSessionStore.getState().setActiveSessionId(other.id));
    expect(screen.queryByText("Original saved input")).toBeNull();
    await act(async () => detail.resolve(new Response(null, { status: 503 })));
    expect(screen.queryByText(/Couldn't read saved input/)).toBeNull();
  } finally {
    await act(async () => otherPage.resolve(Response.json({ items: [] })));
    vi.unstubAllGlobals();
  }
});

it.each(["unmount", "account", "session"])("retires pending saved-input responses after %s", async (exit) => {
  const other = { ...session, id: "other-session", name: "Other chat" };
  useSessionStore.setState({ token: "original-account", sessions: [session, other], mainView: "chat" });
  const refresh = deferred<Response>();
  const pagination = deferred<Response>();
  const dismissal = deferred<Response>();
  const signals: (AbortSignal | null | undefined)[] = [];
  const execution = { state: "withdrawn", state_version: 2, execution_owner_request_id: "saved-request", recoverable_input: true };
  const original = { client_request_id: "saved-client", request_id: "saved-request", execution,
    preview: "Original saved input", attachment_count: 0 };
  let originalReads = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (!url.includes("/submission")) return Response.json([]);
    const token = new Headers(init?.headers).get("Authorization");
    if (token === "Bearer next-account" || url.includes(`/${other.id}/submissions`)) {
      return Response.json({ items: [{ ...original, preview: "Current saved input" }] });
    }
    if (init?.method !== "DELETE" && !url.includes("before=") && ++originalReads === 1) {
      return Response.json({ items: [original], next_cursor: 20 });
    }
    signals.push(init?.signal);
    if (init?.method === "DELETE") return dismissal.promise;
    return url.includes("before=") ? pagination.promise : refresh.promise;
  }));
  try {
    setup();
    const loadMore = await screen.findByRole("button", { name: "Load more saved inputs" });
    act(() => useSessionStore.getState().applyDispatchState(session.id, {
      generation: "saved-input-service", revision: 1, paused: false,
      active_request_id: null, active_operation: null, items: [],
    }));
    fireEvent.click(loadMore);
    fireEvent.click(screen.getByRole("button", { name: "Dismiss notice" }));
    expect(signals).toHaveLength(3);
    if (exit === "unmount") cleanup();
    if (exit === "account") act(() => {
      useSessionStore.getState().setToken("next-account");
      useSessionStore.setState({ activeSessionId: session.id, sessions: [session], mainView: "chat" });
    });
    if (exit === "session") act(() => useSessionStore.getState().setActiveSessionId(other.id));
    expect(signals.map((signal) => signal?.aborted)).toEqual([true, true, true]);
    if (exit !== "unmount") await screen.findByText("Current saved input");
    await act(async () => {
      refresh.resolve(Response.json({ items: [original] }));
      pagination.resolve(Response.json({ items: [{ ...original, client_request_id: "old-page", preview: "Old saved page" }] }));
      dismissal.resolve(new Response(null, { status: 503 }));
    });
    expect(screen.queryByText("Original saved input")).toBeNull();
    expect(screen.queryByText("Old saved page")).toBeNull();
    expect(screen.queryByText(/Couldn't dismiss saved input/)).toBeNull();
    if (exit !== "unmount") expect(screen.getByText("Current saved input")).toBeVisible();
  } finally {
    cleanup();
    useSessionStore.getState().setToken("");
    vi.unstubAllGlobals();
  }
});

it("retires a saved-input restore after editing the draft and clearing it again", async () => {
  useSessionStore.setState({ token: "recoverable-input-test" });
  const detail = deferred<Response>();
  const execution = { state: "withdrawn", state_version: 2, execution_owner_request_id: "old-request", recoverable_input: true };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/submission?client_id=old-client")) return detail.promise;
    if (url.endsWith("/submissions")) return Response.json({ items: [{ client_request_id: "old-client",
      request_id: "old-request", operation: "message", execution, preview: "Original saved input", attachment_count: 0 }] });
    return Response.json([]);
  }));
  try {
    const { input } = setup();
    fireEvent.click(await screen.findByRole("button", { name: "Restore to input" }));
    fireEvent.change(input, { target: { value: "New draft" } });
    fireEvent.change(input, { target: { value: "" } });
    await act(async () => detail.resolve(Response.json({ session_id: session.id, client_request_id: "old-client",
      request_id: "old-request", operation: "message", execution, input: { kind: "message", content: "Original saved input",
        attachment_ids: [], attachments: [] } })));
    expect(input).toHaveValue("");
    expect(screen.getByText(/conversation or draft changed/)).toBeVisible();
  } finally {
    vi.unstubAllGlobals();
  }
});
