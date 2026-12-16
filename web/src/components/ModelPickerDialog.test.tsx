import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { ModelPickerDialog } from "./ModelPickerDialog";
import { ChatSessionHeading } from "./ChatSessionHeading";
import { sessions } from "../lib/sessionList";
import { useSessionStore, type Agent, type CredentialInfo, type SessionInfo } from "../stores/sessionStore";
import { deferred } from "../test-support/deferred";
import { antigravityCatalogFixture, backendCatalogFixture } from "../test-support/backendCatalog";

const session = {
  id: "session1", name: "Existing", working_dir: "/tmp", created_at: "2026-10-11",
  status: "idle", backend: "codex", model: "model-a", reasoning_effort: null,
  claude_session_id: "original-thread", agent_id: "agent1", configuration_version: 2,
} as SessionInfo;
const catalog = {
  default_model: "model-a", default_reasoning_effort: "max",
  reasoning_efforts: ["low", "high", "max", "ultra"],
  service_tiers: ["default", "fast"], default_service_tier: "default",
  models: [
    { id: "model-a", name: "Model A", reasoning_efforts: ["low", "high", "max", "ultra"], service_tiers: ["default", "fast"] },
    { id: "model-b", name: "Model B", reasoning_efforts: ["low", "high"], service_tiers: ["default"] },
  ],
};
let fetchMock: ReturnType<typeof vi.fn>;
const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), {
  status, headers: { "Content-Type": "application/json" },
});

beforeEach(() => {
  useSessionStore.getState().setToken("token");
  useSessionStore.setState({ sessions: [session], agents: [{ id: "agent1", name: "Saved assistant", backend: "codex" } as Agent],
    credentials: [], mainView: "chat", editingAgentId: null,
    backendCatalog: { status: "ready", catalog: backendCatalogFixture(["codex", "claude-code"]) } });
  fetchMock = vi.fn(async (_url: unknown, init?: RequestInit) => {
    if (init?.method === "PATCH") return json({ ...session, ...JSON.parse(String(init.body)) });
    return json(catalog);
  });
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it.each([
  { eventFirst: false, changedEngine: false }, { eventFirst: true, changedEngine: false },
  { eventFirst: false, changedEngine: true },
])("refreshes saved Antigravity settings after a conflict (%j)", async ({ eventFirst, changedEngine }) => {
  const opened = { ...session, backend: "antigravity-cli" as const, defaults_source: "agent" as const, model: null };
  const old = { id: "agent1", name: "Saved assistant", backend: "antigravity-cli", model: "model-a",
    reasoning_effort: "low", updated_at: "2026-10-11T00:00:00Z" } as Agent;
  const delayed = { ...old, updated_at: "2026-10-11T00:00:01Z" };
  const current = { ...old, model: "model-b", reasoning_effort: "high", updated_at: "2026-10-11T00:00:02Z",
    ...(changedEngine ? { backend: "codex" as const, credential_id: "codex-credential", service_tier: "fast" } : {}) };
  useSessionStore.setState({ sessions: [opened], agents: [old],
    credentials: [{ id: "codex-credential", label: "Codex account", backend: "codex" } as CredentialInfo],
    backendCatalog: { status: "ready", catalog: antigravityCatalogFixture() } });
  const agentRead = deferred<Response>();
  const modelReads: Array<string | null | undefined> = [];
  let saves = 0;
  fetchMock.mockImplementation(async (input: unknown, init?: RequestInit) => {
    const url = new URL(String(input), window.location.origin);
    if (init?.method === "PATCH") {
      saves += 1;
      return json({ detail: { code: "configuration_version_conflict" } }, 409);
    }
    if (url.pathname === "/api/agents/agent1") return agentRead.promise;
    if (url.pathname.endsWith("/info")) return json(opened);
    const preview = JSON.parse(url.searchParams.get("preview") ?? "{}");
    const activeAgent = useSessionStore.getState().agents[0];
    if (preview.mode === "saved") return json({ ...catalog, effective_configuration: {
      model: { value: activeAgent.model, source: "agent" },
      reasoning_effort: { value: activeAgent.reasoning_effort, source: "agent" },
      credential_id: { value: null, source: "host" }, service_tier: { value: null, source: "host" },
      issue: null,
    } });
    if (preview.mode === "update") modelReads.push(activeAgent.model);
    return json({ ...catalog, models_verified: true, selected_model_verified: true,
      models: catalog.models.map((option) => ({ ...option, reasoning_effort_support: "supported" })) });
  });
  const show = (open: boolean) => <>
    <ChatSessionHeading session={opened} connected onOpenModel={() => {}} onToggleSidebar={() => {}} />
    <ModelPickerDialog session={opened} open={open} onOpenChange={vi.fn()} />
  </>;
  const view = render(show(true));
  const effort = await screen.findByLabelText("Reasoning effort");
  await waitFor(() => expect(effort).toBeEnabled());
  fireEvent.change(effort, { target: { value: "high" } });
  await waitFor(() => expect(screen.getByRole("button", { name: "Apply" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => String(url).endsWith("/api/agents/agent1"))).toBeTruthy());
  expect(saves).toBe(1);
  expect(screen.queryByText("Current saved settings")).not.toBeInTheDocument();
  if (eventFirst) await act(async () => useSessionStore.getState().upsertAgent(delayed));
  await act(async () => agentRead.resolve(json(current)));
  expect(await screen.findByText("Current saved settings")).toBeVisible();
  expect(await screen.findByText("Agent default (model-b)", { selector: "dd" })).toBeVisible();
  if (changedEngine) {
    expect(screen.getByText("Host sign-in", { selector: "dd" })).toBeVisible();
    expect(screen.getByText("Unsupported", { selector: "dd" })).toBeVisible();
    expect(screen.queryByText("Agent default (Codex account)", { selector: "dd" })).not.toBeInTheDocument();
    expect(screen.queryByText("Agent default (Fast)", { selector: "dd" })).not.toBeInTheDocument();
  }
  expect(screen.getByLabelText("Reasoning effort")).toHaveValue("high");
  await waitFor(() => expect(modelReads).toContain("model-b"));
  expect(useSessionStore.getState().agents[0].model).toBe("model-b");
  if (!eventFirst) await act(async () => useSessionStore.getState().upsertAgent(delayed));
  view.rerender(show(false));
  expect(screen.getByRole("button", { name: /Conversation settings: .*model-b.*high/ })).toBeVisible();
  view.rerender(show(true));
  await waitFor(() => expect(screen.getByLabelText("Model")).toHaveDisplayValue("Agent default (Model B)"));
});

it("rechecks the Agent and reviews a defaults-source-only draft after a conflict", async () => {
  const opened: SessionInfo = { ...session, backend: "antigravity-cli", defaults_source: "backend", model: null };
  const current = { ...opened, configuration_version: opened.configuration_version + 1 };
  const agent = { id: "agent1", name: "Saved assistant", backend: "antigravity-cli", model: null } as Agent;
  useSessionStore.setState({ sessions: [opened], agents: [agent],
    backendCatalog: { status: "ready", catalog: antigravityCatalogFixture() } });
  const message = "model from Agent default. Antigravity could not verify the selected model.";
  let saves = 0;
  let agentReads = 0;
  fetchMock.mockImplementation(async (input: string, init?: RequestInit) => {
    const url = new URL(input, window.location.origin);
    if (init?.method === "PATCH") {
      saves += 1;
      expect(JSON.parse(String(init.body)).defaults_source).toBe("agent");
      return json({ detail: { code: "configuration_version_conflict" } }, 409);
    }
    if (url.pathname.endsWith("/info")) return json(current);
    if (url.pathname === "/api/agents/agent1") {
      agentReads += 1;
      return json({ ...agent, updated_at: "2026-10-11T00:00:02Z" });
    }
    const preview = JSON.parse(url.searchParams.get("preview") ?? "{}");
    const refused = preview.mode === "update" && preview.settings.defaults_source === "agent"
      && preview.settings.expected_configuration_version === current.configuration_version;
    return json({ ...catalog, models_verified: true, selected_model_verified: !refused, effective_configuration: {
      model: { value: refused ? "retired-model" : "model-a", source: refused ? "agent" : "host" },
      reasoning_effort: { value: null, source: "host" }, service_tier: { value: null, source: "host" },
      credential_id: { value: null, source: "host" }, issue: refused ? { field: "model", message } : null,
    } });
  });
  render(<ModelPickerDialog session={opened} open onOpenChange={vi.fn()} />);
  fireEvent.change(screen.getByLabelText("Configuration defaults"), { target: { value: "agent" } });
  await waitFor(() => expect(screen.getByRole("button", { name: "Apply" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  expect(await screen.findByText(message)).toBeVisible();
  expect(agentReads).toBe(1);
  const review = screen.getByRole("region", { name: "Changes to apply" });
  expect(within(review).getByText("Agent default")).toBeVisible();
  expect(screen.getByRole("button", { name: "Apply changes" })).toBeDisabled();
  expect(saves).toBe(1);
});

it("retains an Antigravity defaults-source draft after another client changes the engine", async () => {
  const opened: SessionInfo = { ...session, backend: "antigravity-cli", defaults_source: "backend", model: null,
    has_inputs: false, message_count: 0, claude_session_id: null };
  const saved: SessionInfo = { ...opened, backend: "codex", configuration_version: opened.configuration_version + 1 };
  const agent = { id: "agent1", name: "Saved assistant", backend: "antigravity-cli", model: null } as Agent;
  useSessionStore.setState({ sessions: [opened], agents: [agent],
    backendCatalog: { status: "ready", catalog: antigravityCatalogFixture() } });
  const patches: unknown[] = [];
  fetchMock.mockImplementation(async (input: string, init?: RequestInit) => {
    if (init?.method === "PATCH") {
      const patch = JSON.parse(String(init.body));
      patches.push(patch);
      if (patches.length === 1) return json({ detail: { code: "engine_changed" } }, 409);
      return json({ ...saved, ...patch, configuration_version: saved.configuration_version + 1 });
    }
    if (input.endsWith("/info")) return json(saved);
    if (input.endsWith("/api/agents/agent1")) return json(agent);
    return json({ ...catalog, models_verified: true, selected_model_verified: true });
  });
  const close = vi.fn();
  render(<ModelPickerDialog session={opened} open onOpenChange={close} />);
  fireEvent.change(screen.getByLabelText("Configuration defaults"), { target: { value: "agent" } });
  await waitFor(() => expect(screen.getByRole("button", { name: "Apply" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  expect(await screen.findByText("Current saved settings")).toBeVisible();
  expect(screen.getByRole("radio", { name: "Codex" })).toBeChecked();
  const retained = screen.getByRole("region", { name: "Unapplied edits for Antigravity" });
  expect(within(retained).getByText("Agent default")).toBeVisible();
  expect(within(retained).getByText(/Applying the current changes discards these edits/)).toBeVisible();
  fireEvent.click(screen.getByRole("radio", { name: /^Antigravity/ }));
  expect(screen.getByLabelText("Configuration defaults")).toHaveValue("agent");
  await waitFor(() => expect(screen.getByRole("button", { name: "Apply changes" })).toBeEnabled());
  fireEvent.click(screen.getByRole("button", { name: "Apply changes" }));
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  expect(patches).toEqual([
    { defaults_source: "agent", expected_backend: "antigravity-cli", expected_configuration_version: 2 },
    { backend: "antigravity-cli", defaults_source: "agent", model: null, reasoning_effort: null,
      service_tier: null, credential_id: null, expected_backend: "codex", expected_configuration_version: 3 },
  ]);
});

it("keeps warm Antigravity names selectable across drafts without borrowing target controls", async () => {
  const opened = { ...session, backend: "antigravity-cli" as const, defaults_source: "backend" as const,
    model: "saved-only", reasoning_effort: "low" };
  useSessionStore.setState({ sessions: [opened], backendCatalog: { status: "ready", catalog: antigravityCatalogFixture() } });
  const names = deferred<Response>();
  const initialRead = deferred<Response>();
  const target = deferred<Response>();
  const corrected = deferred<Response>();
  const options = catalog.models.map(({ id, name }) => ({ id, name }));
  const reply = (body: unknown) => new Response(JSON.stringify(body), { headers: { "X-Model-Valid-Ms": "58000" } });
  fetchMock.mockImplementation(async (input: string) => {
    const query = new URL(input, window.location.origin).searchParams;
    if (query.has("candidates_only")) return names.promise;
    const draft = JSON.parse(query.get("preview")!).settings;
    return draft.model === "model-b" ? draft.reasoning_effort ? corrected.promise : target.promise : initialRead.promise;
  });
  render(<ModelPickerDialog session={opened} open onOpenChange={vi.fn()} />);
  const model = screen.getByLabelText("Model");
  const apply = screen.getByRole("button", { name: "Apply" });
  expect(model).toHaveValue("saved-only");
  expect(screen.getByText(/Connecting to Antigravity/)).toBeVisible();
  expect(fetchMock.mock.calls.some(([input]) => !String(input).includes("candidates_only"))).toBe(true);
  await act(async () => names.resolve(reply({ models: options })));
  expect(within(model).getByRole("option", { name: "Model B" })).toBeEnabled();
  fireEvent.change(model, { target: { value: "model-b" } });
  expect(within(model).getByRole("option", { name: "Model A" })).toBeEnabled();
  expect(screen.getByLabelText("Reasoning effort")).toHaveValue("low");
  expect(screen.queryByRole("option", { name: "Deep" })).toBeNull();
  expect(apply).toBeDisabled();
  const confirmed = { models_verified: true, selected_model_verified: true, models: [options[0], {
    ...options[1], reasoning_efforts: ["high"], reasoning_effort_labels: { high: "Deep" }, reasoning_effort_support: "supported",
  }] };
  await act(async () => target.resolve(reply(confirmed)));
  expect(screen.getByRole("option", { name: "Deep" })).toBeEnabled();
  expect(apply).toBeDisabled();
  fireEvent.change(screen.getByLabelText("Reasoning effort"), { target: { value: "high" } });
  expect(apply).toBeDisabled();
  await act(async () => corrected.resolve(reply(confirmed)));
  expect(apply).toBeEnabled();
  await act(async () => initialRead.resolve(reply({ models: [], catalog_error: "Stale result" })));
  expect(model).toHaveValue("model-b");
  expect(screen.queryByText("Stale result")).toBeNull();
});

const runtimeChanged = () => json({ detail: {
  code: "model_scope_changed", message: "The runtime settings changed during model discovery. Try again.",
} }, 503);

it.each(["names first", "target first", "CLI fallback", "probe unavailable", "revised runtime", "access revoked", "scope changed"])(
  "orders Antigravity names independently from target controls (%s)", async (order) => {
    const opened = { ...session, backend: "antigravity-cli" as const, defaults_source: "backend" as const };
    useSessionStore.setState({ sessions: [opened], backendCatalog: { status: "ready", catalog: antigravityCatalogFixture() } });
    const names = deferred<Response>();
    const target = deferred<Response>();
    const read = (data: unknown, observed: number, revision = "same") => new Response(JSON.stringify(data), {
      headers: { "X-Model-Revision": revision, ...(observed ? {
        "X-Model-Observed": String(observed), "X-Model-Valid-Ms": String(observed * 1000),
      } : {}) },
    });
    fetchMock.mockImplementation(async (input: string) => input.includes("candidates_only") ? (await names.promise).clone() : target.promise);
    render(<ModelPickerDialog session={opened} open onOpenChange={vi.fn()} />);
    const model = screen.getByLabelText("Model");
    const showNames = () => act(async () => names.resolve(read({ models: [
      { id: "model-a", name: "Current A" }, { id: "model-c", name: "New C" },
    ] }, 55)));
    const failed = order === "CLI fallback" || order === "revised runtime" || order === "probe unavailable";
    if (order !== "target first") await showNames();
    await act(async () => target.resolve(order === "access revoked" ? json({ detail: "private" }, 403)
      : order === "scope changed" ? runtimeChanged()
      : order === "probe unavailable" ? json({ detail: "Waiting for model probe exit. Retry after cleanup." }, 503)
      : failed ? read({ models: [{ id: "cli", name: "CLI" }], models_verified: false, catalog_error: "Check login" },
        0, order === "revised runtime" ? "different" : "same")
      : read({ ...catalog, models_verified: true, selected_model_verified: true }, 30)));
    if (order === "target first") await showNames();
    if (order === "revised runtime" || order === "access revoked" || order === "scope changed") {
      expect(within(model).queryByRole("option", { name: "New C" })).toBeNull();
      if (order === "scope changed") {
        expect(screen.getByRole("alert")).toHaveTextContent("The runtime settings changed");
        expect(fetchMock.mock.calls.filter(([input]) => String(input).includes("candidates_only"))).toHaveLength(1);
      }
      return;
    }
    expect(await within(model).findByRole("option", { name: "New C" })).toBeEnabled();
    expect(model).toHaveDisplayValue("Current A");
    expect(within(model).queryByRole("option", { name: "Model B" })).toBeNull();
    if (!failed) expect(screen.getByRole("option", { name: "Maximum" })).toBeEnabled();
    else expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
  },
);

it.each([
  ["revision change", "names first"], ["revision change", "target first"],
  ["cache miss after revision change", "names first"], ["cache miss after revision change", "target first"],
  ["change during publication", "names first"], ["change during publication", "target first"],
  ["access denied", "names first"], ["access denied", "target first"],
])("withdraws Antigravity controls on a directory %s (%s)", async (reason, order) => {
  const opened = { ...session, backend: "antigravity-cli" as const, defaults_source: "backend" as const };
  useSessionStore.setState({ sessions: [opened], backendCatalog: { status: "ready", catalog: antigravityCatalogFixture() } });
  const names = deferred<Response>();
  const target = deferred<Response>();
  let retried = false;
  const empty = () => new Response(JSON.stringify({ models: [] }), { headers: { "X-Model-Revision": "R2" } });
  const read = (body: unknown, revision: string) => new Response(JSON.stringify(body), {
    headers: { "X-Model-Revision": revision, "X-Model-Valid-Ms": "30000", "X-Model-Observed": revision === "R1" ? "1" : "2" },
  });
  const verified = { models_verified: true, selected_model_verified: true, models: [
    catalog.models[0], { ...catalog.models[1], reasoning_effort_support: "supported", default_reasoning_effort: "low",
      reasoning_effort_labels: { high: "Deep" } },
  ] };
  fetchMock.mockImplementation(async (input: string) => {
    const query = new URL(input, window.location.origin).searchParams;
    const draft = JSON.parse(query.get("preview")!).settings;
    if (draft.model !== "model-b") return json(catalog);
    if (retried) return query.has("candidates_only") ? empty() : read(verified, "R2");
    return query.has("candidates_only") ? names.promise : target.promise;
  });
  render(<ModelPickerDialog session={opened} open onOpenChange={vi.fn()} />);
  const model = screen.getByLabelText("Model");
  const apply = screen.getByRole("button", { name: "Apply" });
  await within(model).findByRole("option", { name: "Model B" });
  fireEvent.change(model, { target: { value: "model-b" } });
  const showNames = () => act(async () => {
    if (reason === "access denied") names.resolve(json({ detail: "private" }, 403));
    else if (reason === "cache miss after revision change") names.resolve(empty());
    else if (reason === "change during publication") names.resolve(runtimeChanged());
    else names.resolve(read({ models: [{ id: "model-b", name: "New B" }] }, "R2"));
  });
  if (order === "names first") await showNames();
  await act(async () => target.resolve(read(verified, "R1")));
  if (order === "target first") {
    expect(apply).toBeEnabled();
    expect(screen.getByRole("option", { name: "Deep" })).toBeEnabled();
    await showNames();
  }
  expect(apply).toBeDisabled();
  expect(model).toHaveValue("model-b");
  expect(within(model).queryByRole("option", { name: "Model A" })).toBeNull();
  expect(screen.queryByRole("option", { name: "Deep" })).toBeNull();
  expect(screen.getByRole("alert")).toHaveTextContent(reason === "access denied" ? /Access changed/ : /settings changed/i);
  retried = true;
  fireEvent.click(screen.getByRole("button", { name: "Retry catalog" }));
  await waitFor(() => expect(apply).toBeEnabled());
});

it("rereads expired retained names without restarting the pending preview or borrowing its controls", async () => {
  vi.useFakeTimers();
  try {
    const opened = { ...session, backend: "antigravity-cli" as const, defaults_source: "backend" as const };
    useSessionStore.setState({ sessions: [opened], backendCatalog: { status: "ready", catalog: antigravityCatalogFixture() } });
    const pending = deferred<Response>();
    let previews = 0;
    let projections = 0;
    fetchMock.mockImplementation(async (input: string) => {
      const query = new URL(input, window.location.origin).searchParams;
      if (query.has("candidates_only")) {
        if (++projections === 1) return json({ models: [] });
        return new Response(JSON.stringify({ models: [{ id: "model-c", name: "New C" }] }),
          { headers: { "X-Model-Valid-Ms": "45000" } });
      }
      if (++previews !== 1) return pending.promise;
      return new Response(JSON.stringify({ ...catalog, models_verified: true, selected_model_verified: true }),
        { headers: { "X-Model-Valid-Ms": "3000" } });
    });
    await act(async () => { render(<ModelPickerDialog session={opened} open onOpenChange={vi.fn()} />); });
    await act(async () => vi.advanceTimersByTimeAsync(2000));
    const model = screen.getByLabelText("Model");
    fireEvent.change(model, { target: { value: "model-b" } });
    expect(within(model).getByRole("option", { name: "Model A" })).toBeEnabled();
    expect(screen.queryByRole("option", { name: "Maximum" })).toBeNull();
    expect(projections).toBe(1);
    await act(async () => vi.advanceTimersByTimeAsync(1001));
    expect(within(model).queryByRole("option", { name: "Model A" })).toBeNull();
    expect(projections).toBe(2);
    expect(within(model).getByRole("option", { name: "New C" })).toBeEnabled();
    expect(screen.getByText(/Verifying model and reasoning effort/)).toBeVisible();
    expect(screen.queryByRole("option", { name: "Maximum" })).toBeNull();
    expect(model).toHaveValue("model-b");
    expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
    expect(previews).toBe(2);
  } finally {
    vi.useRealTimers();
  }
});

it("keeps an Antigravity selection pending until the provider confirms the target", async () => {
  const opened = { ...session, backend: "antigravity-cli" as const, defaults_source: "backend" as const };
  useSessionStore.setState({ sessions: [opened], backendCatalog: { status: "ready", catalog: antigravityCatalogFixture() } });
  fetchMock.mockImplementation(async (input: unknown) => {
    const url = new URL(String(input), window.location.origin);
    const verified = JSON.parse(url.searchParams.get("preview") ?? "{}").settings?.model !== "model-b";
    return json({ ...catalog, models_verified: true, selected_model_verified: verified,
      catalog_error: verified ? null : "Antigravity could not verify the selected model." });
  });
  render(<ModelPickerDialog session={opened} open onOpenChange={vi.fn()} />);
  const model = await screen.findByLabelText("Model");
  await waitFor(() => expect(model).toBeEnabled());
  fireEvent.change(model, { target: { value: "model-b" } });
  expect(await screen.findByText("Model verification is pending.")).toBeVisible();
  expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
  fireEvent.change(model, { target: { value: "" } });
  await waitFor(() => expect(screen.getByRole("button", { name: "Apply" })).toBeEnabled());
});

it("shows the Antigravity capacity issue once and verifies the same draft on retry", async () => {
  const opened = { ...session, backend: "antigravity-cli" as const, defaults_source: "backend" as const };
  useSessionStore.setState({ sessions: [opened], backendCatalog: { status: "ready", catalog: antigravityCatalogFixture() } });
  const error = "Antigravity model catalog exceeded the 4190208-byte ACP frame limit.";
  fetchMock.mockImplementation(async (input: string) => {
    const query = new URL(input, window.location.origin).searchParams;
    const model = JSON.parse(query.get("preview") ?? "{}").settings?.model ?? "model-a";
    const failed = model === "model-b" && !query.has("refresh");
    return json({
      models: catalog.models.map(({ id, name }) => ({ id, name, reasoning_effort_support: failed ? "unknown" : "unsupported" })),
      models_verified: !failed, selected_model_verified: !failed, catalog_error: failed ? error : null,
      effective_configuration: {
        model: { value: model, source: "session" }, reasoning_effort: { value: null, source: "host" },
        credential_id: { value: null, source: "host" }, service_tier: { value: null, source: "host" },
        issue: failed ? { field: "model", message: `antigravity-cli: model from session override. ${error} Edit session /model settings.` } : null,
      },
    });
  });
  render(<ModelPickerDialog session={opened} open onOpenChange={vi.fn()} />);
  const model = await screen.findByLabelText("Model");
  await waitFor(() => expect(model).toBeEnabled());
  fireEvent.change(model, { target: { value: "model-b" } });
  expect(await screen.findByRole("alert")).toHaveTextContent(error);
  expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
  fireEvent.click(screen.getByRole("button", { name: "Retry catalog" }));
  await waitFor(() => expect(screen.getByRole("button", { name: "Apply" })).toBeEnabled());
  expect(model).toHaveValue("model-b");
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("ignores a late Antigravity effort preview when the user clears the same field", async () => {
  const opened = { ...session, backend: "antigravity-cli" as const, defaults_source: "agent" as const };
  const switched = { id: "agent1", name: "Assistant", backend: "codex", model: "codex-model",
    credential_id: "codex-login", reasoning_effort: "low", service_tier: "fast" } as Agent;
  useSessionStore.setState({ sessions: [opened], agents: [switched],
    backendCatalog: { status: "ready", catalog: antigravityCatalogFixture() } });
  const slow = deferred<Response>();
  const observed: Array<{ reasoning_effort?: string | null }> = [];
  const preview = { ...catalog, service_tiers: [], models: catalog.models.map((option) => ({
    ...option, service_tiers: [], reasoning_effort_support: "supported",
  })),
    models_verified: true, selected_model_verified: true, effective_configuration: {
    model: { value: "model-a", source: "session" }, reasoning_effort: { value: "low", source: "agent" },
    service_tier: { value: null, source: "host" }, credential_id: { value: null, source: "host" }, issue: null,
  } };
  fetchMock.mockImplementation(async (input: unknown, init?: RequestInit) => {
    if (init?.method === "PATCH") return json({ ...opened, configuration_version: 3 });
    const query = new URL(String(input), window.location.origin).searchParams;
    expect(query.has("credential_id")).toBe(false);
    const settings = JSON.parse(query.get("preview") ?? "{}").settings;
    observed.push(settings);
    return settings.reasoning_effort === "high" ? slow.promise : json(preview);
  });

  render(<ModelPickerDialog session={opened} open onOpenChange={vi.fn()} />);
  const effort = await screen.findByLabelText("Reasoning effort");
  await waitFor(() => expect(effort).toBeEnabled());
  expect(effort).toHaveDisplayValue("Agent default (low)");
  expect(screen.queryByLabelText("Speed")).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Use host sign-in" })).not.toBeInTheDocument();
  fireEvent.change(effort, { target: { value: "high" } });
  await waitFor(() => expect(observed.at(-1)).toMatchObject({ reasoning_effort: "high" }));
  fireEvent.change(screen.getByLabelText("Reasoning effort"), { target: { value: "" } });
  await waitFor(() => expect(observed.at(-1)).toMatchObject({ reasoning_effort: null }));
  await act(async () => slow.resolve(json({ ...preview, effective_configuration: {
    ...preview.effective_configuration, issue: { field: "reasoning_effort", message: "Superseded error" },
  } })));
  expect(screen.queryByText("Superseded error")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(fetchMock.mock.calls.some(([, init]) => init?.method === "PATCH")).toBeTruthy());
  const saved = fetchMock.mock.calls.find(([, init]) => init?.method === "PATCH");
  expect(JSON.parse(String(saved?.[1].body))).toEqual({
    reasoning_effort: null, expected_backend: "antigravity-cli", expected_configuration_version: 2,
  });
});

it("cancels both pending Antigravity reads and ignores late answers on retry", async () => {
  const opened = { ...session, backend: "antigravity-cli" as const, defaults_source: "backend" as const };
  useSessionStore.setState({ sessions: [opened], backendCatalog: { status: "ready", catalog: antigravityCatalogFixture() } });
  const delayed = deferred<Response>();
  const signals: AbortSignal[] = [];
  fetchMock.mockImplementation(async (input: string, init: RequestInit) => {
    if (input.includes("refresh=true")) return json({ ...catalog, models_verified: true, selected_model_verified: true });
    signals.push(init.signal!);
    return (await delayed.promise).clone();
  });
  render(<ModelPickerDialog session={opened} open onOpenChange={vi.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: "Cancel check" }));
  expect(signals).toHaveLength(2);
  expect(signals.every((signal) => signal.aborted)).toBe(true);
  expect(screen.getByLabelText("Model")).toHaveValue("model-a");
  fireEvent.click(screen.getByRole("button", { name: "Retry catalog" }));
  await screen.findByRole("option", { name: "Model B" });
  await act(async () => delayed.resolve(json({ models: [], catalog_error: "Stale result" })));
  expect(screen.queryByText("Stale result")).toBeNull();
  expect(screen.getByLabelText("Model")).toHaveDisplayValue("Model A");
});

it("defaults to Normal and changes only speed while retaining the conversation", async () => {
  const close = vi.fn();
  render(<ModelPickerDialog session={session} open onOpenChange={close} />);
  const selector = await screen.findByLabelText("Speed");
  await waitFor(() => expect(selector).toBeEnabled());
  expect(selector).toHaveDisplayValue("Agent default (Normal)");
  expect(selector).not.toHaveTextContent("Ultrafast");
  fireEvent.change(selector, { target: { value: "fast" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  const request = fetchMock.mock.calls.find(([, init]) => init?.method === "PATCH");
  expect(JSON.parse(String(request?.[1].body))).toEqual({ service_tier: "fast", expected_backend: "codex", expected_configuration_version: 2 });
  expect(useSessionStore.getState().sessions[0]).toMatchObject({
    model: "model-a", reasoning_effort: null, service_tier: "fast", claude_session_id: "original-thread",
  });
});

it("shows the newer configuration and waits for confirmation before retrying the retained draft", async () => {
  const opened = { ...session, reasoning_effort: "low", service_tier: "fast" as const };
  const current = { ...opened, configuration_version: 3, model: "model-b",
    reasoning_effort: "high", service_tier: "default" as const };
  const patches: unknown[] = [];
  fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
    if (init?.method === "PATCH") {
      const patch = JSON.parse(String(init.body));
      patches.push(patch);
      if (patches.length === 1) return json({ detail: {
        code: "configuration_version_conflict", message: "The conversation settings changed.",
      } }, 409);
      return json({ ...current, ...patch, configuration_version: 4 });
    }
    return json(String(url).endsWith("/info") ? current : catalog);
  });
  const close = vi.fn();
  const { rerender } = render(<ModelPickerDialog session={opened} open onOpenChange={close} />);
  const effort = await screen.findByLabelText("Reasoning effort");
  await waitFor(() => expect(effort).toBeEnabled());
  rerender(<ModelPickerDialog session={current} open onOpenChange={close} />);
  fireEvent.change(effort, { target: { value: "" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));

  expect(await screen.findByText("Current saved settings")).toBeVisible();
  await waitFor(() => expect(screen.getByLabelText("Model")).toHaveDisplayValue("Model B"));
  expect(effort).toHaveValue("");
  expect(patches).toEqual([{ reasoning_effort: null, expected_backend: "codex", expected_configuration_version: 2 }]);
  expect(close).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Apply changes" }));
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  expect(patches).toEqual([
    { reasoning_effort: null, expected_backend: "codex", expected_configuration_version: 2 },
    { reasoning_effort: null, expected_backend: "codex", expected_configuration_version: 3 },
  ]);
});

it.each([false, true])("rebases edits after an unconfirmed engine switch (switch back: %s)", async (switchBack) => {
  const opened = { ...session, claude_session_id: null, has_inputs: false, message_count: 0 };
  const current: SessionInfo = { ...opened, backend: "claude-code", defaults_source: "backend",
    model: "model-b", reasoning_effort: "low", service_tier: "default", configuration_version: 3 };
  const patches: Record<string, unknown>[] = [];
  fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
    if (init?.method === "PATCH") {
      const patch = JSON.parse(String(init.body));
      patches.push(patch);
      if (patches.length === 1) throw new TypeError("Connection lost");
      if (patches.length === 2) return json({ detail: { code: "configuration_version_conflict" } }, 409);
      return json({ ...current, ...patch, configuration_version: 4 });
    }
    if (String(url).endsWith("/info")) return json(current);
    if (String(url).endsWith(`/sessions/${opened.id}`)) return json({ ...current, messages: [] });
    return json(catalog);
  });
  const close = vi.fn();
  render(<ModelPickerDialog session={opened} open onOpenChange={close} />);
  fireEvent.click(screen.getByRole("radio", { name: "Claude Code" }));
  await waitFor(() => expect(screen.getByLabelText("Reasoning effort")).toBeEnabled());
  fireEvent.change(screen.getByLabelText("Reasoning effort"), { target: { value: "high" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  expect(await screen.findByText("Connection lost")).toBeVisible();
  if (switchBack) fireEvent.click(screen.getByRole("radio", { name: "Codex" }));
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  expect(await screen.findByText("Current saved settings")).toBeVisible();
  await waitFor(() => expect(screen.getByLabelText("Model")).toHaveDisplayValue(switchBack ? "Agent default (Model A)" : "Model B"));
  expect(patches).toHaveLength(2);
  expect(close).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Apply changes" }));
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  expect(patches[2]).toEqual({
    expected_backend: "claude-code", expected_configuration_version: 3,
    ...(switchBack ? { backend: "codex", reasoning_effort: null, model: null, service_tier: null, credential_id: null }
      : { backend: "claude-code", reasoning_effort: "high" }),
  });
});

it("keeps edits to both engines when the saved engine changes during a conflict", async () => {
  const opened = { ...session, claude_session_id: null, has_inputs: false, message_count: 0 };
  const saved: SessionInfo = { ...opened, backend: "claude-code", defaults_source: "backend",
    model: "model-a", reasoning_effort: "high", configuration_version: 3 };
  const patches: unknown[] = [];
  fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
    if (init?.method === "PATCH") {
      const patch = JSON.parse(String(init.body));
      patches.push(patch);
      if (patches.length === 1) return json({ detail: { code: "configuration_version_conflict" } }, 409);
      return json({ ...saved, ...patch, configuration_version: 4 });
    }
    return json(String(url).endsWith("/info") ? saved : catalog);
  });
  const close = vi.fn();
  render(<ModelPickerDialog session={opened} open onOpenChange={close} />);
  const chooseEngine = (name: string) => fireEvent.click(screen.getByRole("radio", { name }));
  const chooseField = async (name: string, value: string) => {
    const selector = await screen.findByLabelText(name);
    await waitFor(() => expect(selector).toBeEnabled());
    fireEvent.change(selector, { target: { value } });
  };
  chooseEngine("Claude Code");
  await chooseField("Model", "model-b");
  await chooseField("Reasoning effort", "low");
  await chooseField("Reasoning effort", "");
  chooseEngine("Codex");
  await chooseField("Reasoning effort", "high");
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));

  expect(await screen.findByText("Current saved settings")).toBeVisible();
  expect(screen.getByLabelText("Reasoning effort")).toHaveValue("high");
  chooseEngine("Claude Code");
  await waitFor(() => expect(screen.getByLabelText("Model")).toHaveDisplayValue("Model B"));
  expect(screen.getByLabelText("Reasoning effort")).toHaveValue("");
  expect(patches).toHaveLength(1);

  fireEvent.click(screen.getByRole("button", { name: "Apply changes" }));
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  expect(patches[1]).toEqual({ backend: "claude-code", model: "model-b", reasoning_effort: null,
    expected_backend: "claude-code", expected_configuration_version: 3 });
});

it.each(["both engines", "engine catalog down", "Claude only"] as const)(
  "can inspect an earlier draft and confirm a clear after another page switches engines (%s)", async (availability) => {
  const opened = { ...session, model: "model-b", reasoning_effort: "low", claude_session_id: null };
  const saved: SessionInfo = { ...opened, backend: "claude-code", defaults_source: "backend",
    model: "model-b", reasoning_effort: "high", configuration_version: 3 };
  const patches: unknown[] = [];
  fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
    if (init?.method === "PATCH") {
      const patch = JSON.parse(String(init.body));
      patches.push(patch);
      if (patches.length === 1) return json({ detail: { code: "configuration_version_conflict" } }, 409);
      return json({ ...saved, ...patch, configuration_version: 4 });
    }
    if (String(url).endsWith("/api/backends")) return json({ detail: "Unavailable" }, 503);
    return json(String(url).endsWith("/info") ? saved : catalog);
  });
  if (availability === "engine catalog down") useSessionStore.setState({ backendCatalog: { status: "idle" } });
  if (availability === "Claude only") useSessionStore.setState({
    backendCatalog: { status: "ready", catalog: backendCatalogFixture(["claude-code"]) },
  });
  const close = vi.fn();
  render(<ModelPickerDialog session={opened} open onOpenChange={close} />);
  const effort = await screen.findByLabelText("Reasoning effort");
  await waitFor(() => expect(effort).toBeEnabled());
  fireEvent.change(screen.getByLabelText("Model"), { target: { value: "model-a" } });
  fireEvent.change(effort, { target: { value: "" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  expect(await screen.findByText("Current saved settings")).toBeVisible();
  expect(screen.getByRole("radio", { name: "Claude Code" })).toBeChecked();
  await waitFor(() => expect(screen.getByLabelText("Reasoning effort")).toHaveValue(""));
  expect(screen.getByLabelText("Model")).toHaveDisplayValue("Model B");
  const retained = screen.getByRole("region", { name: "Unapplied edits for Codex" });
  expect(within(retained).getByText("model-a")).toBeVisible();
  expect(within(retained).getByText(/Applying the current changes discards these edits/)).toBeVisible();
  if (availability === "both engines") {
    expect(screen.getByRole("radio", { name: "Codex" })).toBeEnabled();
  } else {
    expect(screen.queryByRole("radio", { name: "Codex" })).toBeNull();
    expect(within(retained).getByText(/Codex is currently unavailable/)).toBeVisible();
  }
  if (availability === "engine catalog down") {
    await waitFor(() => expect(useSessionStore.getState().backendCatalog.status).toBe("failed"));
  }
  expect(patches).toEqual([{ model: "model-a", reasoning_effort: null,
    expected_backend: "codex", expected_configuration_version: 2 }]);
  expect(close).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Apply changes" }));
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  expect(patches[1]).toEqual({ reasoning_effort: null,
    expected_backend: "claude-code", expected_configuration_version: 3 });
});

it.each([
  ["Clear reasoning effort override", null],
  ["Use earlier reasoning effort choice (high)", "high"],
] as const)("requires a choice when a second conflict restores an older draft: %s", async (choice, effortToSave) => {
  const opened = { ...session, reasoning_effort: "low", claude_session_id: null };
  const claude: SessionInfo = { ...opened, backend: "claude-code", defaults_source: "backend",
    reasoning_effort: "high", configuration_version: 3 };
  const codex: SessionInfo = { ...opened, reasoning_effort: "low", configuration_version: 4 };
  const patches: unknown[] = [];
  fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
    if (init?.method === "PATCH") {
      const patch = JSON.parse(String(init.body));
      patches.push(patch);
      if (patches.length < 3) return json({ detail: { code: "configuration_version_conflict" } }, 409);
      return json({ ...codex, ...patch, configuration_version: 5 });
    }
    return json(String(url).endsWith("/info") ? (patches.length === 1 ? claude : codex) : catalog);
  });
  const close = vi.fn();
  render(<ModelPickerDialog session={opened} open onOpenChange={close} />);
  await waitFor(() => expect(screen.getByLabelText("Reasoning effort")).toBeEnabled());
  fireEvent.change(screen.getByLabelText("Reasoning effort"), { target: { value: "high" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(screen.getByRole("radio", { name: "Claude Code" })).toBeChecked());
  await waitFor(() => expect(screen.getByLabelText("Reasoning effort")).toBeEnabled());
  fireEvent.change(screen.getByLabelText("Reasoning effort"), { target: { value: "" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply changes" }));

  await waitFor(() => expect(screen.getByRole("radio", { name: "Codex" })).toBeChecked());
  const apply = screen.getByRole("button", { name: "Apply changes" });
  expect(apply).toBeDisabled();
  expect(patches).toEqual([
    { reasoning_effort: "high", expected_backend: "codex", expected_configuration_version: 2 },
    { reasoning_effort: null, expected_backend: "claude-code", expected_configuration_version: 3 },
  ]);

  fireEvent.click(screen.getByRole("button", { name: choice }));
  expect(patches).toHaveLength(2);
  expect(apply).toBeEnabled();
  fireEvent.click(apply);
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  expect(patches[2]).toEqual({ reasoning_effort: effortToSave,
    expected_backend: "codex", expected_configuration_version: 4 });
});

it("shows the pending clear even if the new engine catalog is unavailable", async () => {
  const opened = { ...session, reasoning_effort: "low", claude_session_id: null };
  const saved: SessionInfo = { ...opened, backend: "claude-code", defaults_source: "backend",
    reasoning_effort: "high", configuration_version: 3 };
  const patches: unknown[] = [];
  fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
    if (init?.method === "PATCH") {
      const patch = JSON.parse(String(init.body));
      patches.push(patch);
      if (patches.length === 1) return json({ detail: { code: "configuration_version_conflict" } }, 409);
      return json({ ...saved, ...patch, configuration_version: 4 });
    }
    if (String(url).endsWith("/info")) return json(saved);
    if (String(url).includes("/claude-code/models")) return json({ detail: "Catalog unavailable" }, 503);
    return json(catalog);
  });
  const close = vi.fn();
  render(<ModelPickerDialog session={opened} open onOpenChange={close} />);
  const effort = await screen.findByLabelText("Reasoning effort");
  await waitFor(() => expect(effort).toBeEnabled());
  fireEvent.change(effort, { target: { value: "" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Catalog unavailable");
  const changes = screen.getByRole("region", { name: "Changes to apply" });
  expect(within(changes).getByText("Reasoning effort")).toBeVisible();
  expect(within(changes).getByText("Use default")).toBeVisible();
  expect(patches).toHaveLength(1);
  fireEvent.click(screen.getByRole("button", { name: "Apply changes" }));
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  expect(patches[1]).toEqual({ reasoning_effort: null,
    expected_backend: "claude-code", expected_configuration_version: 3 });
});

it("can reselect the saved model and prevent another page's delayed save", async () => {
  const opened = { ...session, configuration_version: 0 };
  let saved = opened;
  const olderPatch = { expected_backend: "codex", expected_configuration_version: 0, model: "model-b" };
  const olderReceived = deferred<void>();
  const pageBFinished = deferred<void>();
  const patches: unknown[] = [];
  fetchMock.mockImplementation(async (_url: unknown, init?: RequestInit) => {
    if (init?.method !== "PATCH") return json(catalog);
    const patch = JSON.parse(String(init.body));
    patches.push(patch);
    if (patch.model === olderPatch.model) {
      olderReceived.resolve();
      await pageBFinished.promise;
    }
    if (patch.expected_configuration_version !== saved.configuration_version) {
      return json({ detail: { code: "configuration_version_conflict" } }, 409);
    }
    saved = { ...saved, model: patch.model, configuration_version: saved.configuration_version + 1 };
    return json(saved);
  });
  const older = fetch("/api/sessions/session1", { method: "PATCH", body: JSON.stringify(olderPatch) });
  await olderReceived.promise;
  try {
    const close = vi.fn();
    render(<ModelPickerDialog session={opened} open onOpenChange={close} />);
    const selector = await screen.findByLabelText("Model");
    await waitFor(() => expect(selector).toBeEnabled());
    fireEvent.change(selector, { target: { value: "model-b" } });
    fireEvent.change(selector, { target: { value: "model-a" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  } finally {
    pageBFinished.resolve();
  }
  expect((await older).status).toBe(409);
  expect(patches).toEqual([olderPatch, { ...olderPatch, model: "model-a" }]);
  expect(saved).toMatchObject({ model: "model-a", configuration_version: 1 });
});

it("uses the conversation engine and shows inherited values on the individual fields", async () => {
  const selected = { ...session, model: "model-b", service_tier: "default" as const };
  useSessionStore.setState({
    sessions: [selected], activeAgentId: "unrelated-agent",
    agents: [{ id: "agent1", backend: "claude-code", model: "model-a", reasoning_effort: "high",
      service_tier: "fast", credential_id: "claude-sign-in" } as Agent],
    credentials: [{ id: "claude-sign-in", label: "Claude sign-in", backend: "claude-code" } as CredentialInfo],
  });
  render(<ModelPickerDialog session={selected} open onOpenChange={vi.fn()} />);
  await waitFor(() => expect(screen.getByLabelText("Model")).toBeEnabled());
  expect(screen.getByRole("radio", { name: "Codex" })).toBeChecked();
  expect(screen.getByLabelText("Model")).toHaveDisplayValue("Model B");
  expect(screen.getByLabelText("Reasoning effort")).toHaveDisplayValue("Agent default (high)");
  expect(screen.getByLabelText("Speed")).toHaveDisplayValue("Normal");
  expect(screen.getByText("Sign-in", { exact: true }).closest("details")).toHaveAttribute("open");
  expect(screen.getByLabelText("Sign-in for this conversation")).toHaveDisplayValue("Agent default (Claude sign-in)");
  expect(screen.queryByRole("button", { name: "Agent settings" })).toBeNull();
});

it.each([
  { backend: "codex", source: "backend", agentEffort: "low", configured: "max", modelEffort: "high", label: "Engine default (max)" },
  { backend: "codex", source: "agent", agentEffort: null, configured: "max", modelEffort: "high", label: "Agent default (max)" },
  { backend: "codex", source: "agent", agentEffort: "low", configured: "max", modelEffort: "high", label: "Agent default (low)" },
  { backend: "codex", source: "agent", agentEffort: null, configured: null, modelEffort: "high", label: "Agent default (high)" },
  { backend: "claude-code", source: "backend", agentEffort: null, configured: null, modelEffort: null, label: "Engine default" },
] as const)("shows $label for $backend effort (Agent: $agentEffort, engine: $configured)", async ({
  backend, source, agentEffort, configured, modelEffort, label,
}) => {
  const selected = { ...session, backend, defaults_source: source };
  useSessionStore.setState({ agents: [{ ...useSessionStore.getState().agents[0], backend, reasoning_effort: agentEffort }] });
  fetchMock.mockResolvedValue(json({ ...catalog, default_reasoning_effort: configured,
    models: [{ ...catalog.models[0], default_reasoning_effort: modelEffort }, catalog.models[1]],
  }));
  render(<ModelPickerDialog session={selected} open onOpenChange={vi.fn()} />);
  const effort = await screen.findByLabelText("Reasoning effort");
  await waitFor(() => expect(effort).toBeEnabled());
  expect(effort).toHaveDisplayValue(label);
});

it("does not describe a selected credential with missing details as the host login", async () => {
  const selected = { ...session, credential_id: "not-loaded" };
  render(<ModelPickerDialog session={selected} open onOpenChange={vi.fn()} />);
  const details = screen.getByText("Sign-in", { exact: true }).closest("details");
  expect(details).not.toHaveAttribute("open");
  fireEvent.click(screen.getByText("Sign-in", { exact: true }));
  expect(screen.getByLabelText("Sign-in for this conversation")).toHaveDisplayValue("Selected sign-in (unavailable)");
  await waitFor(() => expect(screen.getByLabelText("Model")).toBeEnabled());
});

it("shows the backend's binding rejection and keeps the inherited credential source visible", async () => {
  useSessionStore.setState({ agents: [{ id: "agent1", credential_id: "other-backend" } as Agent] });
  fetchMock.mockResolvedValue(json({ detail: "Credential backend does not match the selected backend" }, 400));
  render(<ModelPickerDialog session={session} open onOpenChange={vi.fn()} />);
  expect(await screen.findByText("codex: Credential backend does not match the selected backend")).toBeVisible();
  expect(screen.getByLabelText("Sign-in for this conversation")).toHaveDisplayValue("Agent default (selected credential)");
  expect(fetchMock.mock.calls[0][0]).toBe("/api/backends/codex/models?credential_id=other-backend&saved_model=model-a");
});

it("keeps inherited settings unknown while Agent details are unavailable", () => {
  useSessionStore.setState({ agents: [] });
  render(<ModelPickerDialog session={session} open onOpenChange={vi.fn()} />);
  expect(screen.getByLabelText("Model")).toBeDisabled();
  expect(screen.getByText("Agent defaults are unavailable.")).toBeVisible();
  expect(fetchMock).not.toHaveBeenCalled();
});

it("loads a different engine's directory and sends the complete settings of an empty conversation", async () => {
  const empty = { ...session, claude_session_id: null, message_count: 0, has_inputs: false };
  useSessionStore.setState({ sessions: [empty] });
  fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
    if (init?.method === "PATCH") return json({ ...empty, ...JSON.parse(String(init.body)), defaults_source: "backend" });
    if (String(url).includes("/claude-code/")) {
      return json({ models: [{ id: "sonnet", name: "Sonnet", reasoning_efforts: ["high"], service_tiers: [] }] });
    }
    return json(catalog);
  });
  const close = vi.fn();
  render(<ModelPickerDialog session={empty} open onOpenChange={close} />);
  fireEvent.click(screen.getByRole("radio", { name: "Claude Code" }));
  const model = screen.getByLabelText("Model");
  expect(model).toHaveValue("");
  expect(await screen.findByRole("option", { name: "Sonnet" })).toHaveValue("sonnet");
  expect(screen.queryByRole("option", { name: "Model A" })).toBeNull();
  fireEvent.change(model, { target: { value: "sonnet" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  const request = fetchMock.mock.calls.find(([, init]) => init?.method === "PATCH");
  expect(JSON.parse(String(request?.[1].body))).toEqual({
    backend: "claude-code", expected_backend: "codex", expected_configuration_version: 2, model: "sonnet",
    reasoning_effort: null, service_tier: null, credential_id: null,
  });
  expect(useSessionStore.getState().sessions[0]).toMatchObject({ backend: "claude-code", defaults_source: "backend" });
});

it("discards earlier catalog values while a previously selected engine is refreshing", async () => {
  const refreshing = deferred<Response>();
  const otherEngine = deferred<Response>();
  let codexReads = 0;
  fetchMock.mockImplementation(async (url: unknown) => {
    if (!String(url).includes("/codex/")) return otherEngine.promise;
    return ++codexReads === 1 ? json(catalog) : refreshing.promise;
  });
  render(<ModelPickerDialog session={session} open onOpenChange={vi.fn()} />);
  const model = screen.getByLabelText("Model");
  await screen.findByRole("option", { name: "Model B" });
  fireEvent.change(model, { target: { value: "model-b" } });
  fireEvent.click(screen.getByRole("radio", { name: "Claude Code" }));
  fireEvent.click(screen.getByRole("radio", { name: "Codex" }));
  expect(model).toBeDisabled();
  expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
  await act(async () => otherEngine.resolve(json({ models: [{ id: "other-model", name: "Other Model" }] })));
  expect(model).toBeDisabled();
  await act(async () => refreshing.resolve(json({ ...catalog, models: [{ ...catalog.models[1], name: "Updated Model B" }] })));
  expect(model).toHaveDisplayValue("Updated Model B");
  expect(screen.getByRole("button", { name: "Apply" })).toBeEnabled();
});

it("offers retry when the Codex directory is unreadable", async () => {
  const message = "Codex could not load models for this sign-in. Check the connection and retry.";
  fetchMock.mockResolvedValueOnce(json({ models: [], catalog_error: message }));
  render(<ModelPickerDialog session={session} open onOpenChange={vi.fn()} />);
  expect(await screen.findByRole("alert")).toHaveTextContent(message);
  fireEvent.click(screen.getByRole("button", { name: "Retry catalog" }));
  expect(await screen.findByRole("option", { name: "Model B" })).toHaveValue("model-b");
  expect(screen.queryByText(message)).not.toBeInTheDocument();
});

it("clears saved overrides using the known default when the catalog fails", async () => {
  const saved = { ...session, reasoning_effort: "high", service_tier: "fast" as const };
  useSessionStore.setState({ sessions: [saved] });
  fetchMock.mockResolvedValueOnce(json({ models: [], default_model: "cli-model", catalog_error: "Cannot read catalog" }));
  const close = vi.fn();
  render(<ModelPickerDialog session={saved} open onOpenChange={close} />);
  expect(await screen.findByRole("alert")).toHaveTextContent("Cannot read catalog");
  expect(screen.getByRole("option", { name: "Agent default (cli-model)" })).toBeEnabled();
  for (const label of ["Model", "Reasoning effort", "Speed"]) {
    const control = screen.getByLabelText(label);
    expect(control).toBeEnabled();
    fireEvent.change(control, { target: { value: "" } });
  }
  expect(screen.queryByRole("option", { name: "Model B" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  const request = fetchMock.mock.calls.find(([, init]) => init?.method === "PATCH");
  expect(JSON.parse(String(request?.[1].body))).toEqual({
    expected_backend: "codex", expected_configuration_version: 2, model: null, reasoning_effort: null, service_tier: null,
  });
});

it("keeps a saved model outside the picker and uses its actual capabilities for repairs", async () => {
  const saved = { ...session, model: "hidden", reasoning_effort: "high", service_tier: "fast" as const };
  const reading = deferred<Response>();
  fetchMock.mockImplementation(async () => reading.promise);
  render(<ModelPickerDialog session={saved} open onOpenChange={vi.fn()} />);
  expect(screen.getByLabelText("Reasoning effort")).toHaveDisplayValue("High — deeper reasoning");
  expect(screen.getByLabelText("Speed")).toHaveDisplayValue("Fast");
  expect(screen.queryByText(/unavailable for this model/)).toBeNull();
  await act(async () => reading.resolve(json({ ...catalog, saved_model_options: [
    { id: "hidden", name: "Hidden", reasoning_efforts: ["low"], service_tiers: ["default"] },
  ] })));
  expect(fetchMock.mock.calls[0][0]).toBe("/api/backends/codex/models?saved_model=hidden");
  expect(screen.getByLabelText("Model")).toHaveDisplayValue("hidden · outside catalog");
  expect(screen.getByRole("option", { name: "Low — faster responses" })).toBeEnabled();
  expect(screen.queryByRole("option", { name: "Maximum" })).toBeNull();
  expect(screen.getByRole("option", { name: "Fast — unavailable for this model" })).toBeDisabled();
});

it("shows how to repair an inherited explicit Normal value on Claude", async () => {
  const selected = { ...session, backend: "claude-code" as const };
  useSessionStore.setState({ agents: [{ id: "agent1", backend: "codex", service_tier: "default" } as Agent] });
  fetchMock.mockResolvedValue(json({ models: [], service_tiers: [] }));
  render(<ModelPickerDialog session={selected} open onOpenChange={vi.fn()} />);
  const speed = await screen.findByLabelText("Speed");
  expect(speed).toHaveDisplayValue("Agent default (Normal) — unavailable for this model");
  expect(screen.getByRole("option", { name: "Normal — unavailable for this model" })).toBeDisabled();
  expect(screen.getByText(/expand Model defaults and set Speed/)).toBeVisible();
});

it("asks the user to create a new conversation if the first input won the race", async () => {
  const empty = { ...session, claude_session_id: null, message_count: 0, has_inputs: false };
  useSessionStore.setState({ sessions: [empty] });
  fetchMock.mockImplementation(async (_url: unknown, init?: RequestInit) => init?.method === "PATCH"
    ? json({ detail: { code: "conversation_started", message: "Already started" } }, 409) : json(catalog));
  render(<ModelPickerDialog session={empty} open onOpenChange={vi.fn()} />);
  fireEvent.click(screen.getByRole("radio", { name: "Claude Code" }));
  await waitFor(() => expect(screen.getByLabelText("Model")).toBeEnabled());
  fireEvent.change(screen.getByLabelText("Model"), { target: { value: "model-b" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  expect(await screen.findByRole("button", { name: "New session with Claude Code" })).toBeEnabled();
  expect(screen.getByLabelText("Model")).toHaveValue("model-b");
  expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
});

it("starts a new conversation in the original directory with the same engine", async () => {
  const saved = { ...session, defaults_source: "backend" as const };
  useSessionStore.setState({ sessions: [saved] });
  fetchMock.mockImplementation(async (_url: unknown, init?: RequestInit) => init?.method === "POST"
    ? json({ detail: "Fixture stops after observing the create request" }, 400) : json(catalog));
  render(<ModelPickerDialog session={saved} open createInSameDirectory onOpenChange={vi.fn()} />);
  expect(screen.getByRole("dialog", { name: "New chat in this directory" })).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "New session with Codex" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Fixture stops after observing the create request");
  const write = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
  expect(write?.[0]).toBe("/api/agents/agent1/sessions");
  expect(JSON.parse(String(write?.[1].body))).toEqual({
    working_dir: "/tmp", backend: "codex", defaults_source: "backend", model: "model-a",
    credential_id: null, reasoning_effort: null, service_tier: null,
  });
  expect(fetchMock.mock.calls.some(([, init]) => init?.method === "PATCH")).toBe(false);
});

it("reviews saved evidence before preparing an editable handoff through normal creation", async () => {
  const source = { session_id: session.id, request_id: "original", attempt_id: "attempt", revision: "a".repeat(64) };
  fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
    if (String(url) === `/api/sessions/${session.id}/handoff-draft?request_id=original&attempt_id=attempt`) {
      return json({ source, working_dir: session.working_dir, prompt: "Review the original file change" });
    }
    if (init?.method === "POST") return json({ detail: "Observed handoff creation" }, 409);
    return json(catalog);
  });
  render(<ModelPickerDialog session={session} open createInSameDirectory onOpenChange={vi.fn()}
    handoffSelection={{ request_id: "original", attempt_id: "attempt" }} />);
  fireEvent.click(screen.getByRole("button", { name: "Prepare handoff draft" }));
  fireEvent.click(await screen.findByText("Review handoff draft"));
  expect(screen.getByText("Review the original file change")).toBeVisible();
  expect(fetchMock.mock.calls.some(([, init]) => init?.method === "POST")).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: "New session with Codex" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Observed handoff creation");
  const write = fetchMock.mock.calls.find(([, init]) => init?.method === "POST");
  expect(write?.[0]).toBe("/api/agents/agent1/sessions");
  expect(JSON.parse(String(write?.[1].body))).toMatchObject({ working_dir: "/tmp", handoff_source: source });
});

it("repairs an incompatible inherited credential and effort in one request", async () => {
  const selected = { ...session, model: "model-b" };
  useSessionStore.setState({ sessions: [selected], agents: [{
    id: "agent1", backend: "claude-code", credential_id: "claude-key", reasoning_effort: "max",
  } as Agent], credentials: [
    { id: "claude-key", backend: "claude-code", label: "Claude sign-in" } as CredentialInfo,
    { id: "codex-key", backend: "codex", label: "Codex sign-in" } as CredentialInfo,
  ] });
  fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
    if (init?.method === "PATCH") return json({ ...selected, ...JSON.parse(String(init.body)) });
    if (String(url).includes("credential_id=claude-key")) return json({ detail: "Credential backend mismatch" }, 400);
    return json(catalog);
  });
  const close = vi.fn();
  render(<ModelPickerDialog session={selected} open onOpenChange={close} />);
  expect(await screen.findByText("codex: Credential backend mismatch")).toBeVisible();
  expect(screen.getByLabelText("Reasoning effort")).toBeDisabled();
  fireEvent.change(screen.getByLabelText("Sign-in for this conversation"), { target: { value: "codex-key" } });
  await waitFor(() => expect(screen.getByLabelText("Reasoning effort")).toBeEnabled());
  fireEvent.change(screen.getByLabelText("Reasoning effort"), { target: { value: "low" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  const changes = fetchMock.mock.calls.filter(([, init]) => init?.method === "PATCH");
  expect(changes).toHaveLength(1);
  expect(JSON.parse(String(changes[0][1].body))).toEqual({ credential_id: "codex-key", reasoning_effort: "low", expected_backend: "codex", expected_configuration_version: 2 });
  expect(useSessionStore.getState().sessions[0]).toMatchObject({
    backend: "codex", model: "model-b", credential_id: "codex-key", reasoning_effort: "low", claude_session_id: "original-thread",
  });
});

it("restores credential inheritance without changing other overrides", async () => {
  const selected = { ...session, credential_id: "session-key", reasoning_effort: "high" };
  useSessionStore.setState({ sessions: [selected], agents: [{ id: "agent1", credential_id: "agent-key" } as Agent], credentials: [
    { id: "agent-key", backend: "codex", label: "Agent sign-in" } as CredentialInfo,
    { id: "session-key", backend: "codex", label: "Session sign-in" } as CredentialInfo,
  ] });
  fetchMock.mockImplementation(async (_url: unknown, init?: RequestInit) => init?.method === "PATCH"
    ? json({ ...selected, ...JSON.parse(String(init.body)) }) : json(catalog));
  const close = vi.fn();
  render(<ModelPickerDialog session={selected} open onOpenChange={close} />);
  await waitFor(() => expect(screen.getByLabelText("Reasoning effort")).toBeEnabled());
  fireEvent.change(screen.getByLabelText("Sign-in for this conversation"), { target: { value: "" } });
  await waitFor(() => expect(fetchMock.mock.calls.some(([url]) => new URL(String(url), window.location.origin)
    .searchParams.get("credential_id") === "agent-key")).toBe(true));
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  const request = fetchMock.mock.calls.find(([, init]) => init?.method === "PATCH");
  expect(JSON.parse(String(request?.[1].body))).toEqual({ credential_id: null, expected_backend: "codex", expected_configuration_version: 2 });
  expect(useSessionStore.getState().sessions[0]).toMatchObject({ model: "model-a", reasoning_effort: "high", credential_id: null });
});

it.each([200, 400, 503])("a late model-settings response for another session does not close or write errors into this dialog (%s)", async (status) => {
  let finish!: (response: Response) => void;
  fetchMock.mockImplementation(async (_url: unknown, init?: RequestInit) => init?.method === "PATCH"
    ? new Promise<Response>((resolve) => { finish = resolve; }) : json(catalog));
  const a = { ...session, id: "a" }, b = { ...session, id: "b", model: "model-b" };
  useSessionStore.setState({ sessions: [a, b] });
  const close = vi.fn(), applied = vi.fn();
  const { rerender } = render(<ModelPickerDialog session={a} open onOpenChange={close} onApplied={applied} />);
  await waitFor(() => expect(screen.getByLabelText("Reasoning effort")).toBeEnabled());
  fireEvent.change(screen.getByLabelText("Reasoning effort"), { target: { value: "low" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(finish).toBeTypeOf("function"));
  rerender(<ModelPickerDialog session={b} open onOpenChange={close} onApplied={applied} />);
  await act(async () => finish(status === 200 ? json({ ...a, reasoning_effort: "low" }) : json({ detail: "Original A failure" }, status)));
  expect(close).not.toHaveBeenCalled();
  expect(applied).not.toHaveBeenCalled();
  expect(screen.queryByText("Original A failure")).toBeNull();
  expect(screen.getByLabelText("Model")).toHaveValue("model-b");
  expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
  expect(useSessionStore.getState().sessions.find((s) => s.id === "b")?.reasoning_effort).toBeNull();
  if (status === 200) expect(useSessionStore.getState().sessions.find((s) => s.id === "a")?.reasoning_effort).toBe("low");
});

it("confirms a model write that succeeds after reconnect has already read the old settings", async () => {
  const accountGeneration = useSessionStore.getState().accountGeneration;
  const first = { socket: {}, accountGeneration }, second = { socket: {}, accountGeneration };
  let finish!: (response: Response) => void;
  let saved = false;
  fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
    if (init?.method === "PATCH") return new Promise<Response>((resolve) => { finish = resolve; });
    if (String(url).endsWith("/api/sessions")) return json([{ ...session, service_tier: saved ? "fast" : null }]);
    return json(catalog);
  });
  await act(async () => { sessions.connect(first); });
  render(<ModelPickerDialog session={session} open onOpenChange={vi.fn()} />);
  await waitFor(() => expect(screen.getByLabelText("Speed")).toBeEnabled());
  fireEvent.change(screen.getByLabelText("Speed"), { target: { value: "fast" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(finish).toBeTypeOf("function"));
  await act(async () => { sessions.disconnect(first); sessions.connect(second); });
  expect(useSessionStore.getState().sessions[0].service_tier).toBeNull();
  await act(async () => { saved = true; finish(json({ ...session, service_tier: "fast" })); });
  await waitFor(() => expect(useSessionStore.getState().sessions[0].service_tier).toBe("fast"));
  expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/api/sessions"))).toHaveLength(3);
  expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "PATCH")).toHaveLength(1);
  sessions.disconnect(second);
});

it("can explicitly use Normal over an agent's Fast default and restore inheritance", async () => {
  useSessionStore.setState({ agents: [{ id: "agent1", service_tier: "fast" } as Agent] });
  const selected = { ...session, service_tier: "fast" as const };
  const { rerender } = render(<ModelPickerDialog session={selected} open onOpenChange={vi.fn()} />);
  await waitFor(() => expect(screen.getByLabelText("Speed")).toBeEnabled());
  expect(screen.getByLabelText("Speed")).toHaveTextContent("Agent default (Fast)");
  fireEvent.change(screen.getByLabelText("Speed"), { target: { value: "default" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(fetchMock.mock.calls.some(([, init]) => init?.method === "PATCH")).toBe(true));
  const request = fetchMock.mock.calls.find(([, init]) => init?.method === "PATCH");
  expect(JSON.parse(String(request?.[1].body))).toEqual({ service_tier: "default", expected_backend: "codex", expected_configuration_version: 2 });
  const normal = { ...session, service_tier: "default" as const };
  rerender(<ModelPickerDialog session={normal} open={false} onOpenChange={vi.fn()} />);
  rerender(<ModelPickerDialog session={normal} open onOpenChange={vi.fn()} />);
  await waitFor(() => expect(screen.getByLabelText("Speed")).toBeEnabled());
  fireEvent.change(screen.getByLabelText("Speed"), { target: { value: "" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "PATCH")).toHaveLength(2));
  const requests = fetchMock.mock.calls.filter(([, init]) => init?.method === "PATCH");
  expect(JSON.parse(String(requests[1][1].body))).toEqual({ service_tier: null, expected_backend: "codex", expected_configuration_version: 2 });
});

it.each(["codex", "claude-code"] as const)("%s changes effort alone and preserves the model, thread and concurrent sessions", async (backend) => {
  const selected = { ...session, backend };
  useSessionStore.setState({ sessions: [selected] });
  const close = vi.fn();
  render(<ModelPickerDialog session={selected} open onOpenChange={close} />);
  const selector = await screen.findByLabelText("Reasoning effort");
  await waitFor(() => expect(selector).toBeEnabled());
  expect(selector).toHaveTextContent("Agent default (max)");
  act(() => useSessionStore.setState({ sessions: [selected, { ...selected, id: "added-elsewhere" }] }));
  fireEvent.change(selector, { target: { value: "high" } });
  expect(selector).toHaveValue("high");
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  const request = fetchMock.mock.calls.find(([, init]) => init?.method === "PATCH");
  expect(JSON.parse(String(request?.[1].body))).toEqual({ reasoning_effort: "high", expected_backend: backend, expected_configuration_version: 2 });
  const updated = useSessionStore.getState().sessions;
  expect(updated).toHaveLength(2);
  expect(updated[0]).toMatchObject({ model: "model-a", reasoning_effort: "high", claude_session_id: "original-thread" });
});

it("offers strengths supported by the selected model and can restore inheritance independently", async () => {
  const selected = { ...session, reasoning_effort: "high" };
  render(<ModelPickerDialog session={selected} open onOpenChange={vi.fn()} />);
  await waitFor(() => expect(screen.getByLabelText("Reasoning effort")).toBeEnabled());
  fireEvent.change(screen.getByLabelText("Model"), { target: { value: "model-b" } });
  expect(screen.getByLabelText("Reasoning effort")).not.toHaveTextContent("Ultra");
  expect(screen.queryByLabelText("Speed")).toBeNull();
  fireEvent.change(screen.getByLabelText("Reasoning effort"), { target: { value: "" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await waitFor(() => expect(fetchMock.mock.calls.some(([, init]) => init?.method === "PATCH")).toBe(true));
  const request = fetchMock.mock.calls.find(([, init]) => init?.method === "PATCH");
  expect(JSON.parse(String(request?.[1].body))).toEqual({ model: "model-b", reasoning_effort: null, expected_backend: "codex", expected_configuration_version: 2 });
});

it.each([
  ["exit_pending", /Retry after cleanup/], ["exit_failed", /Contact the administrator/],
] as const)("explains a catalog failure (%s) without replacing the saved model", async (code, message) => {
  fetchMock.mockImplementation(async () => json({ code, detail: "private" }, 503));
  render(<ModelPickerDialog session={session} open onOpenChange={vi.fn()} />);
  expect(await screen.findByText(message)).toBeVisible();
  expect(screen.queryByText(/private/)).not.toBeInTheDocument();
  expect(screen.getByLabelText("Model")).toHaveValue(session.model);
});

it("shows a server rejection and keeps the saved settings", async () => {
  fetchMock.mockImplementation(async (_url: unknown, init?: RequestInit) =>
    init?.method === "PATCH" ? json({ detail: "Effort unavailable for this model" }, 400) : json(catalog),
  );
  const close = vi.fn();
  render(<ModelPickerDialog session={session} open onOpenChange={close} />);
  await waitFor(() => expect(screen.getByLabelText("Reasoning effort")).toBeEnabled());
  fireEvent.change(screen.getByLabelText("Reasoning effort"), { target: { value: "high" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  expect(await screen.findByText("Effort unavailable for this model")).toBeVisible();
  expect(screen.getByLabelText("Reasoning effort")).toHaveValue("high");
  fireEvent.change(screen.getByLabelText("Reasoning effort"), { target: { value: "" } });
  expect(screen.getByRole("button", { name: "Apply" })).toBeEnabled();
  expect(close).not.toHaveBeenCalled();
  expect(useSessionStore.getState().sessions[0].reasoning_effort).toBeNull();
});

it("checks saved settings after a misleading 503 without submitting the draft again", async () => {
  const patches: unknown[] = [];
  const saved = { ...session, reasoning_effort: "high", configuration_version: 3 };
  let reads = 0;
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
    if (init?.method === "PATCH") {
      patches.push(JSON.parse(String(init.body)));
      return json({ detail: "Model settings rejected" }, 503);
    }
    if (url.includes("/models")) return json(catalog);
    if (url.endsWith("/info")) {
      reads++;
      return reads === 1 ? json({}, 503) : json(saved);
    }
    return json({}, 503);
  });
  const close = vi.fn();
  render(<ModelPickerDialog session={session} open onOpenChange={close} />);
  const effort = await screen.findByLabelText("Reasoning effort");
  await waitFor(() => expect(effort).toBeEnabled());
  fireEvent.change(effort, { target: { value: "high" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  expect(await screen.findByText(/Save result unknown/)).toBeVisible();
  expect(screen.queryByText("Model settings rejected")).toBeNull();
  expect(patches).toHaveLength(1);
  expect(effort).toHaveValue("high");
  fireEvent.change(effort, { target: { value: "low" } });
  fireEvent.click(screen.getByRole("button", { name: "Check saved values" }));
  expect(await screen.findByText(/Could not read current settings/)).toBeVisible();
  expect(screen.getByText(/Save result unknown/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Check saved values" }));
  const panel = await screen.findByText("Current saved settings");
  expect(panel.parentElement).toHaveTextContent("Reasoning efforthigh");
  expect(effort).toHaveValue("low");
  expect(patches).toHaveLength(1);
  expect(close).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Apply changes" })).toBeEnabled();
});

it.each([
  { failure: "network", message: "Connection lost after save" },
  { failure: "deadline", message: "Saving conversation settings could not be confirmed." },
  { failure: 408, message: "Could not confirm the save (HTTP 408)." },
  { failure: 503, message: "Could not confirm the save (HTTP 503)." },
] as const)("restores inheritance after an unconfirmed PATCH ($failure)", async ({ failure, message }) => {
  let saved = { ...session };
  const snapshot = deferred<Response>();
  const originalReply = deferred<Response>();
  const patches: unknown[] = [];
  const dispatch = { generation: "model-service", revision: 0, paused: false,
    active_request_id: null, active_operation: null, items: [] };
  useSessionStore.setState({ dispatchGeneration: dispatch.generation });
  fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
    if (init?.method === "PATCH") {
      const patch = JSON.parse(String(init.body));
      patches.push(patch);
      if (patch.expected_configuration_version !== saved.configuration_version) {
        return json({ detail: { code: "configuration_version_conflict" } }, 409);
      }
      saved = { ...saved, ...patch, configuration_version: saved.configuration_version + 1 };
      if (patches.length === 1) {
        if (failure === "network") throw new Error(message);
        if (failure === "deadline") return originalReply.promise;
        return json({}, failure);
      }
      return json(saved);
    }
    if (String(url).includes("/models")) return json(catalog);
    if (String(url).endsWith("/info")) return json(saved);
    if (String(url).endsWith(`/api/sessions/${session.id}?view=browser`)) return snapshot.promise;
    if (String(url).endsWith("/api/sessions")) return json([saved]);
    return json([]);
  });
  const close = vi.fn(), applied = vi.fn();
  function Settings() {
    const observed = useSessionStore((state) => state.sessions.find((item) => item.id === session.id));
    return observed ? <ModelPickerDialog session={observed} open onOpenChange={close} onApplied={applied} /> : null;
  }
  render(<Settings />);
  const effort = await screen.findByLabelText("Reasoning effort");
  await waitFor(() => expect(effort).toBeEnabled());
  const apply = screen.getByRole("button", { name: "Apply" });
  expect(effort).toHaveValue("");
  fireEvent.change(effort, { target: { value: "low" } });
  if (failure === "deadline") {
    vi.useFakeTimers();
    try {
      fireEvent.click(apply);
      const request = fetchMock.mock.calls.find(([, init]) => init?.method === "PATCH");
      expect(request?.[1]?.signal?.aborted).toBe(false);
      await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
      expect(request?.[1]?.signal?.aborted).toBe(true);
    } finally { vi.useRealTimers(); }
  } else {
    fireEvent.click(apply);
  }
  expect(await screen.findByText(message)).toBeVisible();
  expect(saved.reasoning_effort).toBe("low");

  fireEvent.change(effort, { target: { value: "" } });
  if (failure === "deadline") {
    await act(async () => originalReply.resolve(json(saved)));
    expect(close).not.toHaveBeenCalled();
    expect(applied).not.toHaveBeenCalled();
    expect(effort).toHaveValue("");
    expect(apply).toBeEnabled();
  }
  saved = { ...saved, service_tier: "fast" };
  await act(async () => snapshot.resolve(json({ ...saved, messages: [], dispatch_state: dispatch, active_attempt: null })));
  expect(useSessionStore.getState().sessions[0]).toMatchObject({ reasoning_effort: "low", service_tier: "fast" });
  expect(effort).toHaveValue("");
  expect(screen.getByLabelText("Speed")).toHaveValue("");
  expect(apply).toBeEnabled();
  fireEvent.click(apply);
  expect(await screen.findByText("Current saved settings")).toBeVisible();
  expect(effort).toHaveValue("");
  expect(close).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Apply changes" }));
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  expect(patches).toEqual([
    { reasoning_effort: "low", expected_backend: "codex", expected_configuration_version: 2 },
    { reasoning_effort: null, expected_backend: "codex", expected_configuration_version: 2 },
    { reasoning_effort: null, expected_backend: "codex", expected_configuration_version: 3 },
  ]);
  expect(saved).toMatchObject({ reasoning_effort: null, service_tier: "fast" });
});

it("keeps an earlier unconfirmed field after a later PATCH is rejected", async () => {
  const patches: unknown[] = [];
  fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
    if (init?.method !== "PATCH") {
      return String(url).includes("/models") ? json(catalog) : json({ detail: "Unavailable" }, 503);
    }
    const patch = JSON.parse(String(init.body));
    patches.push(patch);
    if (patches.length === 1) throw new Error("Connection lost after save");
    if (patch.service_tier === "fast") return json({ detail: "Speed unavailable for this model" }, 400);
    return json({ ...session, ...patch });
  });
  const close = vi.fn();
  render(<ModelPickerDialog session={session} open onOpenChange={close} />);
  const effort = await screen.findByLabelText("Reasoning effort");
  const speed = screen.getByLabelText("Speed");
  const apply = screen.getByRole("button", { name: "Apply" });
  await waitFor(() => expect(effort).toBeEnabled());
  fireEvent.change(effort, { target: { value: "low" } });
  fireEvent.click(apply);
  expect(await screen.findByText("Connection lost after save")).toBeVisible();

  fireEvent.change(effort, { target: { value: "" } });
  fireEvent.change(speed, { target: { value: "fast" } });
  fireEvent.click(apply);
  expect(await screen.findByText("Speed unavailable for this model")).toBeVisible();

  fireEvent.change(speed, { target: { value: "" } });
  expect(apply).toBeEnabled();
  fireEvent.click(apply);
  await waitFor(() => expect(close).toHaveBeenCalledWith(false));
  expect(patches).toEqual([
    { reasoning_effort: "low", expected_backend: "codex", expected_configuration_version: 2 },
    { reasoning_effort: null, service_tier: "fast", expected_backend: "codex", expected_configuration_version: 2 },
    { reasoning_effort: null, service_tier: null, expected_backend: "codex", expected_configuration_version: 2 },
  ]);
});

it("checks the original save after an unconfirmed creation without repeating either write", async () => {
  const writes: string[] = [];
  let reads = 0;
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
    if (init?.method === "PATCH" || init?.method === "POST") {
      writes.push(init.method);
      return json({}, 503);
    }
    if (url.endsWith("/api/sessions/session1/info")) {
      reads++;
      return reads === 1 ? json({}, 503) : json({ ...session, reasoning_effort: "high", configuration_version: 3 });
    }
    if (url.endsWith("/api/sessions")) return json([session]);
    if (url.includes("/models")) return json(catalog);
    return json({}, 503);
  });
  render(<ModelPickerDialog session={session} open onOpenChange={vi.fn()} />);
  const effort = await screen.findByLabelText("Reasoning effort");
  await waitFor(() => expect(effort).toBeEnabled());
  fireEvent.change(effort, { target: { value: "high" } });
  fireEvent.click(screen.getByRole("button", { name: "Apply" }));
  await screen.findByText(/Save result unknown/);
  fireEvent.change(effort, { target: { value: "low" } });
  fireEvent.click(screen.getByRole("radio", { name: "Claude Code" }));
  const create = screen.getByRole("button", { name: "New session with Claude Code" });
  fireEvent.click(create);
  const notice = await screen.findByText(/Creation could not be confirmed/);
  const check = screen.getByRole("button", { name: "Check saved values" });
  fireEvent.click(check);
  expect(await screen.findByText(/Could not read current settings/)).toBeVisible();
  expect(notice).toBeVisible();
  expect(create).toBeDisabled();
  fireEvent.click(check);
  const saved = await screen.findByText("Current saved settings");
  expect(saved.parentElement).toHaveTextContent("Reasoning efforthigh");
  expect(screen.getByRole("region", { name: "Unapplied edits for Codex" })).toHaveTextContent("Reasoning effortlow");
  expect(notice).toBeVisible();
  expect(create).toBeDisabled();
  fireEvent.submit(create.closest("form")!);
  expect(reads).toBe(2);
  expect(writes).toEqual(["PATCH", "POST"]);
});

it("blocks a duplicate POST after creation could not be confirmed", async () => {
  fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
    if (init?.method === "POST") return json({}, 503);
    if (String(url).endsWith("/api/sessions")) return json([session]);
    return json(catalog);
  });
  const close = vi.fn();
  render(<ModelPickerDialog session={session} open onOpenChange={close} />);
  fireEvent.click(screen.getByRole("radio", { name: "Claude Code" }));
  const create = screen.getByRole("button", { name: "New session with Claude Code" });
  fireEvent.click(create);
  expect(await screen.findByText("Creation could not be confirmed. Check the session list before creating another conversation.")).toBeVisible();
  expect(create).toBeDisabled();
  fireEvent.submit(create.closest("form")!);
  expect(fetchMock.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  expect(close).not.toHaveBeenCalled();
});

it.each([
  ["account", 200], ["account", 503], ["service", 200], ["service", 503],
  ["connection", 200], ["connection", 503], ["view-return", 200],
] as const)(
  "does not apply an old opening's notice or close after %s changes (HTTP %s)", async (transition, status) => {
    useSessionStore.setState({ dispatchGeneration: "original-service" });
    const receipt = deferred<Response>();
    let saved = false;
    fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
      if (init?.method === "PATCH") return receipt.promise;
      if (String(url).endsWith("/api/sessions")) return json([{ ...session, model: saved ? "model-b" : session.model }]);
      return json(catalog);
    });
    const close = vi.fn(), applied = vi.fn();
    render(<ModelPickerDialog session={session} open onOpenChange={close} onApplied={applied} />);
    await waitFor(() => expect(screen.getByLabelText("Model")).toBeEnabled());
    fireEvent.change(screen.getByLabelText("Model"), { target: { value: "model-b" } });
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    act(() => {
      const store = useSessionStore.getState();
      if (transition === "account") store.setToken("foreign-account");
      else if (transition === "service") useSessionStore.setState({ dispatchGeneration: "replacement-service" });
      else if (transition === "connection") sessions.connect({ socket: {}, accountGeneration: store.accountGeneration });
      else { store.openManage("connectors"); store.showChat(); }
    });
    if (transition === "service") expect(useSessionStore.getState().dispatchGeneration).toBe("replacement-service");
    await act(async () => {
      saved = status === 200;
      receipt.resolve(saved ? json({ ...session, model: "model-b" }) : json({ detail: "Original save failure" }, status));
    });
    expect(applied).not.toHaveBeenCalled();
    expect(close).toHaveBeenCalledTimes(transition === "view-return" ? 1 : 0);
    expect(screen.queryByText("Original save failure")).toBeNull();
    if (transition === "account") {
      expect(useSessionStore.getState().sessions).toEqual([]);
      expect(screen.getByRole("button", { name: "Apply" })).toBeDisabled();
    } else if (status === 503) {
      const model = screen.getByLabelText("Model");
      expect(model).toHaveValue("model-b");
      fireEvent.change(model, { target: { value: "model-a" } });
      expect(screen.getByRole("button", { name: "Apply" })).toBeEnabled();
    } else {
      await waitFor(() => expect(useSessionStore.getState().sessions[0].model).toBe("model-b"));
    }
  });
