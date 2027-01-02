import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { ConnectorCatalogEntry, ConnectorInstallationInfo } from "../api";
import { deferred } from "../test-support/deferred";
import { useSessionStore } from "../stores/sessionStore";
import { ConnectorsPage } from "./ConnectorsPage";

const inst = (id = "i1", label = "Work GitHub"): ConnectorInstallationInfo => ({
  id, kind: "github", label, auth_type: "oauth", external_account_id: id,
  scopes: [], enable_by_default: false, needs_reconnect: false,
  token_expires_at: "2030-01-01", last_refresh_error_code: null, created_at: "now",
});

const customEntry = (version = "gen-1"): ConnectorCatalogEntry => ({
  kind: "linear", display_name: "Linear", category: "custom", allows_multiple: true,
  available: true, scopes: [], custom: true, authorize_url: "https://linear.test/auth",
  setup_steps: [],
  definition_version: version,
});

beforeEach(() => {
  useSessionStore.setState({
    ...useSessionStore.getInitialState(),
    token: "tok-confirm",
    accountGeneration: useSessionStore.getState().accountGeneration + 1,
    connectorInstallations: [inst()],
    connectorCatalog: [customEntry()],
  });
});

afterEach(() => {
  cleanup();
  useSessionStore.getState().setToken("");
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("shows active and archived affected agents, handles empty bindings, degrades transient failure, and cancels with zero DELETE", async () => {
  let deletes = 0;
  let mode: "list" | "empty" | "fail" = "list";
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const path = new URL(url).pathname;
    if (init?.method === "DELETE") { deletes++; return new Response(null, { status: 204 }); }
    if (path.endsWith("/agents")) {
      if (mode === "fail") return new Response("down", { status: 503 });
      if (mode === "empty") return Response.json([]);
      return Response.json([
        { id: "a1", name: "Alpha", archived: false },
        { id: "a2", name: "Old Bot", archived: true },
      ]);
    }
    return Response.json(path === "/api/connectors" ? [inst()] : [customEntry()]);
  }));

  render(<ConnectorsPage onToggleSidebar={() => {}} />);
  // Always visible (not opacity-0)
  const trigger = screen.getByRole("button", { name: "Disconnect Work GitHub" });
  expect(trigger.className).not.toContain("opacity-0");

  // 1. Active + archived list
  fireEvent.click(trigger);
  const dialog = await screen.findByRole("dialog");
  await within(dialog).findByText("Alpha");
  expect(within(dialog).getByText("Old Bot")).toBeVisible();
  expect(within(dialog).getByText("archived")).toBeVisible();
  fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(deletes).toBe(0);

  // 2. Empty bindings
  mode = "empty";
  fireEvent.click(trigger);
  await within(await screen.findByRole("dialog")).findByText(/No agents are currently bound/i);
  fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));

  // 3. Transient failure degrades without blocking explicit confirmation
  mode = "fail";
  fireEvent.click(trigger);
  const degraded = await screen.findByRole("dialog");
  await within(degraded).findByText(/Could not load bound agents right now/i);
  expect(within(degraded).getByRole("button", { name: "Disconnect" })).toBeEnabled();
  expect(deletes).toBe(0);
});

it("deduplicates double-click disconnect DELETE and closes cleanly on account switch", async () => {
  let deletes = 0;
  const del = deferred<Response>();
  const impact = deferred<Response>();
  let aborted = false;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const path = new URL(url).pathname;
    if (init?.method === "DELETE") { deletes++; return del.promise; }
    if (path.endsWith("/agents")) {
      init?.signal?.addEventListener("abort", () => { aborted = true; });
      return impact.promise;
    }
    return Response.json(path === "/api/connectors" ? [inst()] : [customEntry()]);
  }));

  render(<ConnectorsPage onToggleSidebar={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "Disconnect Work GitHub" }));
  const dialog = await screen.findByRole("dialog");
  const confirm = within(dialog).getByRole("button", { name: "Disconnect" });
  fireEvent.click(confirm);
  fireEvent.click(confirm);
  expect(deletes).toBe(1);
  act(() => {
    useSessionStore.setState({ accountGeneration: useSessionStore.getState().accountGeneration + 1, token: "other" });
  });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(aborted).toBe(true);
});

it("blocks custom connector removal on impact failure with retry and rejects stale version with 409", async () => {
  let impactCalls = 0;
  let deleteCalls = 0;
  let version = "gen-1";
  let impactMode: "fail" | "ok" | "conflict" = "fail";
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const parsed = new URL(url);
    if (parsed.pathname === "/api/connectors/custom/linear/impact") {
      impactCalls++;
      if (impactMode === "fail") return new Response(JSON.stringify({ detail: "boom" }), { status: 503 });
      if (impactMode === "conflict") return new Response(JSON.stringify({ detail: "stale" }), { status: 409 });
      return Response.json({ kind: "linear", definition_version: parsed.searchParams.get("version"), installation_count: 2 });
    }
    if (parsed.pathname === "/api/connectors/custom/linear" && init?.method === "DELETE") {
      deleteCalls++;
      return new Response(JSON.stringify({ detail: "changed" }), { status: 409 });
    }
    return Response.json(parsed.pathname === "/api/connectors/catalog" ? [customEntry(version)] : []);
  }));

  render(<ConnectorsPage onToggleSidebar={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "+ New Connector" }));
  fireEvent.click(await screen.findByTitle("Remove connector"));

  // Failed impact count disables confirm and offers retry
  await screen.findByText(/Could not check installation count/i);
  expect(screen.getByRole("button", { name: "Confirm remove" })).toBeDisabled();
  expect(deleteCalls).toBe(0);

  // Retry succeeds with cross-account count 2
  impactMode = "ok";
  fireEvent.click(screen.getByRole("button", { name: "Retry impact check" }));
  await screen.findByText(/2 installations across all accounts/i);
  const confirm = screen.getByRole("button", { name: "Confirm remove" });
  await waitFor(() => expect(confirm).toBeEnabled());

  // 409 at DELETE closes confirmation, refreshes catalog, keeps new definition
  version = "gen-2";
  fireEvent.click(confirm);
  await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
  expect(deleteCalls).toBe(1);
  expect(await screen.findByRole("alert")).toHaveTextContent(/changed before removal/i);
  expect(impactCalls).toBe(2);

  // 409 at impact check closes confirmation with zero extra DELETE
  impactMode = "conflict";
  fireEvent.click(await screen.findByTitle("Remove connector"));
  await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
  expect(deleteCalls).toBe(1);
});

it("preserves in-progress OAuth waiting state when custom removal confirmation is cancelled", async () => {
  vi.spyOn(window, "open").mockReturnValue(null);
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    const parsed = new URL(url);
    if (parsed.pathname === "/api/connectors/custom/linear/impact") {
      return Response.json({ kind: "linear", definition_version: "gen-1", installation_count: 1 });
    }
    if (parsed.pathname === "/api/connectors/oauth/start") {
      return Response.json({ login_id: "login-1", authorize_url: "https://linear.test/auth" });
    }
    if (parsed.pathname.includes("/oauth/status/")) {
      return Response.json({ status: "pending" });
    }
    return Response.json(parsed.pathname === "/api/connectors/catalog" ? [customEntry()] : []);
  }));

  render(<ConnectorsPage onToggleSidebar={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "+ New Connector" }));
  fireEvent.click(await screen.findByRole("button", { name: "Connect" }));
  await screen.findByText("Waiting for sign-in…");
  expect(screen.getByTitle("Remove connector")).toBeDisabled();
  fireEvent.click(screen.getByTitle("Remove connector"));
  expect(screen.queryByRole("alertdialog")).toBeNull();
  expect(screen.getByText("Waiting for sign-in…")).toBeVisible();
});

it("allows opening and cancelling custom removal confirmation without starting or breaking OAuth", async () => {
  let deletes = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    const parsed = new URL(url);
    if (init?.method === "DELETE") { deletes++; return new Response(null, { status: 204 }); }
    if (parsed.pathname === "/api/connectors/custom/linear/impact") {
      return Response.json({ kind: "linear", definition_version: "gen-1", installation_count: 1 });
    }
    return Response.json(parsed.pathname === "/api/connectors/catalog" ? [customEntry()] : []);
  }));

  render(<ConnectorsPage onToggleSidebar={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "+ New Connector" }));
  fireEvent.click(await screen.findByTitle("Remove connector"));
  await screen.findByText(/1 installation across all accounts/i);
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  await waitFor(() => expect(screen.queryByRole("alertdialog")).toBeNull());
  expect(deletes).toBe(0);
});
