import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import * as api from "../api/connectors";
import type { ConnectorCatalogEntry, ConnectorInstallationInfo, ConnectorOAuthStatusResponse } from "../api";
import { useSessionStore } from "../stores/sessionStore";
import { ConnectorsPage } from "./ConnectorsPage";
import { deferred } from "../test-support/deferred";

vi.mock("../api/connectors", () => ({
  cancelConnectorOAuth: vi.fn(), createCustomConnector: vi.fn(), deleteCustomConnector: vi.fn(),
  deleteInstallation: vi.fn(), fetchCatalog: vi.fn(), fetchInstallations: vi.fn(),
  getOAuthClient: vi.fn(), pollConnectorOAuth: vi.fn(), setOAuthClient: vi.fn(), startConnectorOAuth: vi.fn(),
}));

beforeEach(() => {
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "oauth-account", dispatchGeneration: "service-a" });
  vi.mocked(api.fetchCatalog).mockResolvedValue([{ kind: "fake", display_name: "Fake", available: true, authorize_url: "https://fake.test/auth" } as ConnectorCatalogEntry]);
  vi.mocked(api.fetchInstallations).mockResolvedValue([]);
  vi.mocked(api.startConnectorOAuth).mockResolvedValue({ login_id: "original-login", authorize_url: "https://fake.test/auth" });
  vi.spyOn(window, "open").mockReturnValue(null);
});

afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.clearAllMocks(); });

it.each([
  ["Set up", "Client ID"],
  ["Add custom connector", "Slug"],
])("keeps the %s draft while an earlier login finishes confirming its installation", async (action, field) => {
  vi.mocked(api.fetchCatalog).mockResolvedValue([
    { kind: "fake", display_name: "Fake", available: true, authorize_url: "https://fake.test/auth" },
    { kind: "second", display_name: "Second", available: false },
  ] as ConnectorCatalogEntry[]);
  vi.mocked(api.cancelConnectorOAuth).mockResolvedValue({ status: "success", installation_id: "saved", message: null });
  const read = deferred<ConnectorInstallationInfo[]>();
  render(<ConnectorsPage onToggleSidebar={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "+ New Connector" }));
  fireEvent.click(await screen.findByRole("button", { name: "Connect" }));
  await screen.findByText("Waiting for sign-in in the opened tab…");
  vi.mocked(api.fetchInstallations).mockReturnValueOnce(read.promise);
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  await waitFor(() => expect(api.fetchInstallations).toHaveBeenCalledTimes(2));
  fireEvent.click(screen.getByRole("button", { name: action }));
  fireEvent.change(await screen.findByLabelText(field), { target: { value: "new-draft" } });
  const installed: ConnectorInstallationInfo[] = [{
    id: "saved", kind: "fake", label: "Saved account", auth_type: "oauth", scopes: [],
    enable_by_default: false, needs_reconnect: false, created_at: "2026-10-27T00:00:00Z",
  }];
  await act(async () => read.resolve(installed));
  expect(useSessionStore.getState().connectorInstallations).toEqual(installed);
  expect(screen.getByLabelText(field)).toHaveValue("new-draft");
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  expect(screen.queryByRole("dialog")).toBeNull();
});

it.each(["success", "cancelled"] as const)("waits for authoritative %s when closing a pending connection", async (status) => {
  let reply!: (result: ConnectorOAuthStatusResponse) => void;
  vi.mocked(api.cancelConnectorOAuth).mockImplementation(() => new Promise((resolve) => { reply = resolve; }));
  const view = render(<ConnectorsPage onToggleSidebar={() => {}} />);
  fireEvent.click(view.container.querySelector(".btn-connector-add")!);
  fireEvent.click(await screen.findByRole("button", { name: "Connect" }));
  await screen.findByText("Waiting for sign-in in the opened tab…");
  fireEvent.click(screen.getByRole("button", { name: "Close" }));
  await screen.findByText("Confirming connection cancellation…");
  expect(api.cancelConnectorOAuth).toHaveBeenCalledWith("oauth-account", "original-login");
  const connected = [{ id: "saved-installation", kind: "fake", label: "Connected account", needs_reconnect: false } as ConnectorInstallationInfo];
  vi.mocked(api.fetchInstallations).mockResolvedValue(connected);
  await act(async () => reply({ status, installation_id: status === "success" ? "saved-installation" : null, message: null }));
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(useSessionStore.getState().connectorInstallations).toEqual(status === "success" ? connected : []);
});

it.each(["waiting", "cancelling"] as const)("disables mutation buttons while OAuth is %s so cancellation state cannot be dropped", async (phase) => {
  vi.mocked(api.fetchCatalog).mockResolvedValue([
    { kind: "fake", display_name: "Fake", available: true, authorize_url: "https://fake.test/auth" },
    { kind: "second", display_name: "Second", available: false },
    { kind: "custom", display_name: "Custom", available: true, custom: true, authorize_url: "https://custom.test/auth" },
  ] as ConnectorCatalogEntry[]);
  let reply!: (result: ConnectorOAuthStatusResponse) => void;
  vi.mocked(api.cancelConnectorOAuth).mockImplementation(() => new Promise((resolve) => { reply = resolve; }));
  const view = render(<ConnectorsPage onToggleSidebar={() => {}} />);
  fireEvent.click(view.container.querySelector(".btn-connector-add")!);
  const connectButtons = await screen.findAllByRole("button", { name: "Connect" });
  fireEvent.click(connectButtons[0]);
  await screen.findByText("Waiting for sign-in in the opened tab…");
  if (phase === "cancelling") {
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await screen.findByText("Confirming connection cancellation…");
  }

  expect(screen.getByRole("button", { name: "Set up" })).toBeDisabled();
  expect(screen.getByRole("button", { name: /Add custom connector/ })).toBeDisabled();
  expect(screen.getByTitle("Remove connector")).toBeDisabled();
  for (const btn of screen.getAllByRole("button", { name: "Connect" })) {
    expect(btn).toBeDisabled();
  }

  fireEvent.click(screen.getByRole("button", { name: "Set up" }));
  fireEvent.click(screen.getByRole("button", { name: /Add custom connector/ }));
  fireEvent.click(screen.getByTitle("Remove connector"));
  expect(api.deleteCustomConnector).not.toHaveBeenCalled();
  expect(screen.queryByLabelText("Client ID")).toBeNull();
  expect(screen.queryByLabelText("Slug")).toBeNull();
  expect(
    screen.getByText(phase === "waiting" ? "Waiting for sign-in in the opened tab…" : "Confirming connection cancellation…"),
  ).toBeVisible();

  if (phase === "cancelling") {
    await act(async () => reply({ status: "cancelled", installation_id: null, message: null }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  }
});

it.each(["Set up", "Add custom connector"] as const)(
  "settles an earlier starting OAuth under original identity without opening a tab or altering the new %s form",
  async (action) => {
    vi.mocked(api.fetchCatalog).mockResolvedValue([
      { kind: "fake", display_name: "Fake", available: true, authorize_url: "https://fake.test/auth" },
      { kind: "second", display_name: "Second", available: false },
    ] as ConnectorCatalogEntry[]);
    const start = deferred<{ login_id: string; authorize_url: string }>();
    const cancel = deferred<ConnectorOAuthStatusResponse>();
    vi.mocked(api.startConnectorOAuth).mockReturnValueOnce(start.promise);
    vi.mocked(api.cancelConnectorOAuth).mockReturnValueOnce(cancel.promise);

    render(<ConnectorsPage onToggleSidebar={() => {}} />);
    fireEvent.click(screen.getByRole("button", { name: "+ New Connector" }));
    fireEvent.click(await screen.findByRole("button", { name: "Connect" }));
    await screen.findByText("Starting sign-in…");

    fireEvent.click(screen.getByRole("button", { name: action }));
    const field = action === "Set up" ? "Client ID" : "Slug";
    fireEvent.change(await screen.findByLabelText(field), { target: { value: "fresh-draft" } });

    await act(async () => start.resolve({ login_id: "old-start", authorize_url: "https://fake.test/auth" }));
    expect(api.cancelConnectorOAuth).toHaveBeenCalledWith("oauth-account", "old-start");
    expect(window.open).not.toHaveBeenCalled();

    const installed: ConnectorInstallationInfo[] = [{
      id: "old-saved", kind: "fake", label: "Old saved", auth_type: "oauth", scopes: [],
      enable_by_default: false, needs_reconnect: false, created_at: "2026-10-27T00:00:00Z",
    }];
    vi.mocked(api.fetchInstallations).mockResolvedValueOnce(installed);
    await act(async () => cancel.resolve({ status: "success", installation_id: "old-saved", message: null }));

    await waitFor(() => expect(useSessionStore.getState().connectorInstallations).toEqual(installed));
    expect(screen.getByRole("dialog")).toBeVisible();
    expect(screen.getByLabelText(field)).toHaveValue("fresh-draft");
  },
);

it("adopts the first server dispatch generation during cold start and still retires on a later generation change", async () => {
  useSessionStore.setState({
    ...useSessionStore.getInitialState(),
    token: "oauth-account",
    dispatchGeneration: null,
    retiredDispatchGenerations: [],
  });
  vi.mocked(api.cancelConnectorOAuth).mockResolvedValue({ status: "cancelled", installation_id: null, message: null });

  render(<ConnectorsPage onToggleSidebar={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "+ New Connector" }));
  fireEvent.click(await screen.findByRole("button", { name: "Connect" }));
  await screen.findByText("Waiting for sign-in in the opened tab…");

  act(() => {
    useSessionStore.setState({ dispatchGeneration: "service-1", retiredDispatchGenerations: [] });
  });
  expect(screen.getByText("Waiting for sign-in in the opened tab…")).toBeVisible();
  expect(api.cancelConnectorOAuth).not.toHaveBeenCalled();

  act(() => {
    useSessionStore.setState({ dispatchGeneration: "service-2", retiredDispatchGenerations: ["service-1"] });
  });
  await waitFor(() => expect(api.cancelConnectorOAuth).toHaveBeenCalledWith("oauth-account", "original-login"));
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("retires cold-start OAuth when retiredDispatchGenerations becomes non-empty", async () => {
  useSessionStore.setState({
    ...useSessionStore.getInitialState(),
    token: "oauth-account",
    dispatchGeneration: null,
    retiredDispatchGenerations: [],
  });
  vi.mocked(api.cancelConnectorOAuth).mockResolvedValue({ status: "cancelled", installation_id: null, message: null });

  render(<ConnectorsPage onToggleSidebar={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "+ New Connector" }));
  fireEvent.click(await screen.findByRole("button", { name: "Connect" }));
  await screen.findByText("Waiting for sign-in in the opened tab…");

  act(() => {
    useSessionStore.setState({ dispatchGeneration: null, retiredDispatchGenerations: ["service-old"] });
  });
  await waitFor(() => expect(api.cancelConnectorOAuth).toHaveBeenCalledWith("oauth-account", "original-login"));
  expect(screen.queryByRole("dialog")).toBeNull();
});

it.each([
  { blocked: true, guidance: "Pop-up was blocked by your browser." },
  { blocked: false, guidance: "Tab didn't open?" },
])("renders a clickable manual sign-in link in waiting state (popupBlocked=$blocked)", async ({ blocked, guidance }) => {
  vi.spyOn(window, "open").mockReturnValue(blocked ? null : ({} as Window));
  render(<ConnectorsPage onToggleSidebar={() => {}} />);
  fireEvent.click(screen.getByRole("button", { name: "+ New Connector" }));
  fireEvent.click(await screen.findByRole("button", { name: "Connect" }));
  await screen.findByText("Waiting for sign-in in the opened tab…");

  expect(screen.getByText(new RegExp(guidance))).toBeVisible();
  const link = screen.getByRole("link", { name: "Open sign-in page" });
  expect(link).toHaveAttribute("href", "https://fake.test/auth");
  expect(link).toHaveAttribute("target", "_blank");
  expect(link).toHaveAttribute("rel", "noopener noreferrer");
});
