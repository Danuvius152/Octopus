import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ApplicationView } from "./ApplicationView";
import { applications } from "../lib/applicationList";
import { useSessionStore, type Application } from "../stores/sessionStore";
import { deferred } from "../test-support/deferred";

const app = (id: string, patch: Partial<Application> = {}): Application => ({
  id, name: `App ${id}`, description: "", icon: "", agent_id: "agent", session_id: null,
  writer_exit_unconfirmed: false,
  latest_build: { state: "unknown", request_id: null, error: null },
  app_dir: `/tmp/${id}`, entrypoint: "index.html", status: "ready", error: null,
  archived: false, pinned: true, pin_order: 1, created_at: "2026-01-01", updated_at: "2026-01-01", last_built_at: null,
  ...patch,
});
const json = (value: unknown, status = 200) => new Response(JSON.stringify(value), {
  status, headers: { "Content-Type": "application/json" },
});
let rows: Application[];
let transport: ReturnType<typeof vi.fn>;
const box = () => screen.getByRole("textbox") as HTMLTextAreaElement;
function open() { fireEvent.click(document.querySelector(".btn-application-iterate")!); }
function select(id: string) { act(() => useSessionStore.setState({ activeApplicationId: id })); }
function edit(value: string) { fireEvent.change(box(), { target: { value } }); }
function send() { fireEvent.click(screen.getByLabelText("Send the change request")); }

beforeEach(() => {
  sessionStorage.clear();
  useSessionStore.getState().setToken("draft-token");
  useSessionStore.getState().setIdentity({ user_id: "draft-account", label: "Draft account", is_admin: false });
  rows = [app("a"), app("b")];
  useSessionStore.setState({ applications: rows, activeApplicationId: "a", mainView: "application" });
  transport = vi.fn(async () => json(rows));
  vi.stubGlobal("fetch", transport);
});
afterEach(() => {
  vi.useRealTimers();
  cleanup();
  vi.restoreAllMocks();
  useSessionStore.getState().setToken("");
  vi.unstubAllGlobals();
});

it.each(["current", "reconnected"])("bounds headers and body together and checks the %s list without replay", async connection => {
  vi.useFakeTimers();
  const headers = deferred<Response>(), body = deferred<Application>();
  const response = json({});
  vi.spyOn(response, "json").mockReturnValue(body.promise);
  transport.mockImplementation((url: unknown) => String(url).endsWith("/a/build") ? headers.promise : Promise.resolve(json(rows)));
  render(<ApplicationView onToggleSidebar={() => {}} />);
  open(); edit("request"); send();
  await act(() => vi.advanceTimersByTimeAsync(29_000));
  await act(async () => headers.resolve(response));
  expect(screen.getByLabelText("Send the change request")).toBeDisabled();
  if (connection === "reconnected") {
    await act(async () => { useSessionStore.setState({ dispatchGeneration: "replacement-service" }); });
  }
  const reads = () => transport.mock.calls.filter(([url]) => String(url).endsWith("/api/applications")).length;
  const beforeTimeout = reads();
  if (connection === "reconnected") expect(beforeTimeout).toBeGreaterThan(0);
  await act(() => vi.advanceTimersByTimeAsync(1_000));
  expect(screen.getByText(/Outcome unknown.*original build session/)).toBeVisible();
  expect(box().value).toBe("request");
  expect(sessionStorage.getItem('octopus.text-draft.v1:["draft-account","application","a"]')).toBeNull();
  expect(screen.getByLabelText("Send the change request")).not.toBeDisabled();
  expect(reads()).toBeGreaterThan(beforeTimeout);
  fireEvent.keyDown(document, { key: "Escape" });
  open(); edit("next request");
  await act(async () => body.resolve(app("a", { status: "building" })));
  expect(box().value).toBe("next request");
  expect(useSessionStore.getState().applications[0].status).toBe("ready");
  const posts = transport.mock.calls.filter(([url]) => String(url).endsWith("/a/build"));
  expect(posts).toHaveLength(1);
  expect(JSON.parse(posts[0][1].body)).toEqual({ prompt: "request" });
  expect(posts[0][1].signal.aborted).toBe(true);
});

it.each([
  ["null body", null, false],
  ["invalid JSON", undefined, false],
  ["malformed diagnostic", { ...app("a"), latest_build: { state: "failed", error: {} } }, false],
  ["wrong App", app("b"), false],
  ["wrong App after reconnect", app("b"), false],
  ["incomplete row", { id: "a", archived: false }, false],
  ["missing build state", { ...app("a"), latest_build: {} }, false],
  ["malformed status", { ...app("a"), status: "accepted" }, false],
  ["newer edit", { id: "a", archived: false }, true],
] as const)("preserves the draft after a 200 with %s without replay", async (scenario, receipt, edited) => {
  const build = deferred<Response>();
  const refresh = deferred<Response>();
  const key = 'octopus.text-draft.v1:["draft-account","application","a"]';
  transport.mockImplementation((url: unknown) => String(url).endsWith("/a/build") ? build.promise : refresh.promise);
  render(<ApplicationView onToggleSidebar={() => {}} />);
  open(); edit("submitted A"); send();
  if (edited) edit("edited A");
  if (scenario === "wrong App after reconnect") {
    act(() => useSessionStore.setState({ dispatchGeneration: "replacement-service" }));
  }
  await act(async () => build.resolve(json(receipt)));
  expect(useSessionStore.getState().applications).toEqual(rows);
  expect(screen.getByText(/Outcome unknown.*original build session/)).toBeVisible();
  expect(box().value).toBe(edited ? "edited A" : "submitted A");
  expect(sessionStorage.getItem(key)).toBe(box().value);
  await act(async () => refresh.resolve(json(rows)));
  expect(transport.mock.calls.filter(([url]) => String(url).endsWith("/a/build"))).toHaveLength(1);
});

it("keeps an explicitly refused change with the server reason", async () => {
  transport.mockImplementation((url: unknown) => Promise.resolve(String(url).endsWith("/a/build")
    ? json({ detail: "Original agent archived" }, 409) : json(rows)));
  render(<ApplicationView onToggleSidebar={() => {}} />);
  open(); edit("change"); send();
  expect(await screen.findByText("Original agent archived")).toBeVisible();
  expect(box().value).toBe("change");
  expect(sessionStorage.getItem('octopus.text-draft.v1:["draft-account","application","a"]')).toBe("change");
  expect(screen.queryByText(/Outcome unknown/)).toBeNull();
});

it("does not restore a missing App's submitted text before its deletion event arrives", async () => {
  const refresh = deferred<Response>();
  transport.mockImplementation((url: unknown) => String(url).endsWith("/a/build")
    ? Promise.resolve(json({ detail: "Application not found" }, 404)) : refresh.promise);
  render(<ApplicationView onToggleSidebar={() => {}} />);
  open(); edit("old request"); send();
  expect(await screen.findByText("Application not found")).toBeVisible();
  const key = 'octopus.text-draft.v1:["draft-account","application","a"]';
  expect(sessionStorage.getItem(key)).toBeNull();
  await act(async () => refresh.resolve(json([app("b")])));
  await waitFor(() => expect(useSessionStore.getState().applications.map(row => row.id)).toEqual(["b"]));
  expect(sessionStorage.getItem(key)).toBeNull();
  expect(transport.mock.calls.filter(([url]) => String(url).endsWith("/a/build"))).toHaveLength(1);
});

it.each([408, 503])("keeps the submitted text only in memory after HTTP %s", async status => {
  transport.mockImplementation(async (url: unknown) => String(url).endsWith("/a/build")
    ? json({ detail: "Unavailable" }, status) : json(rows));
  render(<ApplicationView onToggleSidebar={() => {}} />);
  open(); edit("check first"); send();
  expect(await screen.findByText(/Outcome unknown.*original build session/)).toBeVisible();
  expect(box().value).toBe("check first");
  expect(sessionStorage.getItem('octopus.text-draft.v1:["draft-account","application","a"]')).toBeNull();
  expect(transport.mock.calls.filter(([url]) => String(url).endsWith("/a/build"))).toHaveLength(1);
});

it.each([true, false])("restores a refusal after closing the panel (writable: %s)", async writable => {
  const build = deferred<Response>();
  transport.mockImplementation((url: unknown) => String(url).endsWith("/a/build") ? build.promise : Promise.resolve(json(rows)));
  render(<ApplicationView onToggleSidebar={() => {}} />);
  open(); edit("  change  "); send();
  fireEvent.keyDown(document, { key: "Escape" });
  const key = 'octopus.text-draft.v1:["draft-account","application","a"]';
  expect(sessionStorage.getItem(key)).toBeNull();
  if (!writable) vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new DOMException("denied"); });
  await act(async () => build.resolve(json({ detail: "Busy" }, 409)));
  expect(sessionStorage.getItem(key)).toBe(writable ? "  change  " : null);
  if (!writable) expect(screen.getByText(/Text draft could not be saved/)).toBeVisible();
  open();
  expect(box().value).toBe("  change  ");
  expect(screen.getByText("Busy")).toBeVisible();
});

it("keeps B's draft and dialog when A's build is acknowledged, and still adopts A's result", async () => {
  const build = deferred<Response>();
  transport.mockImplementation((url: unknown) => String(url).endsWith("/a/build") ? build.promise : Promise.resolve(json(rows)));
  render(<ApplicationView onToggleSidebar={() => {}} />);
  open(); edit("change A"); send();
  select("b");
  if (!screen.queryByRole("textbox")) open();
  edit("new B draft");
  expect(screen.getByLabelText("Send the change request")).not.toBeDisabled();
  rows = [app("a", { status: "building" }), app("b")];
  await act(async () => build.resolve(json(rows[0])));
  await waitFor(() => expect(box().value).toBe("new B draft"));
  expect(screen.getByLabelText("Send the change request")).not.toBeDisabled();
  expect(useSessionStore.getState().applications.find(row => row.id === "a")?.status).toBe("building");
  select("a"); open();
  expect(box().value).toBe("");
});

it("restores only after the stable account is confirmed, without submitting", () => {
  useSessionStore.getState().setIdentity(null);
  sessionStorage.setItem('octopus.text-draft.v1:["draft-account","application","a"]', "saved before refresh");
  render(<ApplicationView onToggleSidebar={() => {}} />);
  open();
  expect(box().value).toBe("");
  act(() => useSessionStore.getState().setIdentity({ user_id: "draft-account", label: "Draft account", is_admin: false }));
  expect(box().value).toBe("saved before refresh");
  expect(transport).not.toHaveBeenCalled();
});

it.each(["newer A", "submitted A"])("keeps a newer edit of %s on acknowledgment", async (newText) => {
  const build = deferred<Response>();
  transport.mockImplementation((url: unknown) => String(url).endsWith("/a/build") ? build.promise : Promise.resolve(json(rows)));
  render(<ApplicationView onToggleSidebar={() => {}} />);
  open(); edit("submitted A");
  const key = 'octopus.text-draft.v1:["draft-account","application","a"]';
  expect(sessionStorage.getItem(key)).toBe("submitted A");
  send();
  expect(box().value).toBe("submitted A");
  expect(sessionStorage.getItem(key)).toBeNull();
  edit("newer A");
  if (newText === "submitted A") edit(newText);
  await act(async () => build.resolve(json(app("a"))));
  expect(box().value).toBe(newText);
  expect(sessionStorage.getItem(key)).toBe(newText);
  expect(screen.getByLabelText("Send the change request")).not.toBeDisabled();
});

it.each(["valid", "wrong App"])("keeps restored text across identity refresh and a %s receipt", async (receipt) => {
  const key = 'octopus.text-draft.v1:["draft-account","application","a"]';
  sessionStorage.setItem(key, "first saved draft");
  const build = deferred<Response>();
  transport.mockImplementation((url: unknown) => String(url).endsWith("/a/build") ? build.promise : Promise.resolve(json(rows)));
  render(<ApplicationView onToggleSidebar={() => {}} />);
  open(); send();
  expect(sessionStorage.getItem(key)).toBeNull();
  const identity = useSessionStore.getState().identity;
  act(() => useSessionStore.getState().setIdentity(null));
  if (receipt === "valid") sessionStorage.setItem(key, "another saved draft");
  act(() => useSessionStore.getState().setIdentity(identity));
  await act(async () => build.resolve(json(app(receipt === "valid" ? "a" : "b"))));
  expect(box().value).toBe(receipt === "valid" ? "another saved draft" : "first saved draft");
  expect(sessionStorage.getItem(key)).toBe(box().value);
});

it.each([409, 503])("retires the deleted record before a late HTTP %s build response", async status => {
  const build = deferred<Response>(), deletion = deferred<Response>(), list = deferred<Response>();
  transport.mockImplementation((url: unknown, init?: RequestInit) => {
    if (init?.method === "DELETE") return deletion.promise;
    return String(url).endsWith("/a/build") ? build.promise : list.promise;
  });
  const view = render(<ApplicationView onToggleSidebar={() => {}} />);
  open(); edit("old A"); send(); edit("edited A");
  let removed!: Promise<void>;
  act(() => { removed = applications.remove("a", true); });
  act(() => applications.receive({ type: "application_updated", application: app("b", { name: "Changed B" }) }));
  await act(async () => { deletion.resolve(new Response(null, { status: 204 })); await removed; });
  expect(sessionStorage.getItem('octopus.text-draft.v1:["draft-account","application","a"]')).toBeNull();
  view.unmount();
  render(<ApplicationView onToggleSidebar={() => {}} />); open(); edit("fresh record");
  await act(async () => build.resolve(json({ detail: "old build failed" }, status)));
  expect(box().value).toBe("fresh record");
  expect(sessionStorage.getItem('octopus.text-draft.v1:["draft-account","application","a"]')).toBe("fresh record");
  expect(screen.queryByText(/old build failed/)).toBeNull();
  expect(screen.getByLabelText("Send the change request")).not.toBeDisabled();
});

it.each(["switch", "reopen"])("does not close a new A dialog after %s, while clearing only the acknowledged version", async mode => {
  const build = deferred<Response>();
  transport.mockImplementation((url: unknown) => String(url).endsWith("/a/build") ? build.promise : Promise.resolve(json(rows)));
  render(<ApplicationView onToggleSidebar={() => {}} />);
  open(); edit("original A"); send();
  if (mode === "switch") { select("b"); select("a"); }
  else fireEvent.keyDown(document, { key: "Escape" });
  open();
  expect(box().value).toBe("original A");
  expect(screen.getByLabelText("Send the change request")).toBeDisabled();
  await act(async () => build.resolve(json(app("a"))));
  expect(box().value).toBe("");
  expect(sessionStorage.getItem('octopus.text-draft.v1:["draft-account","application","a"]')).toBeNull();
  expect(screen.getByRole("dialog")).toBeVisible();
});

it("retains a failed A request and error only on A, including after unmount", async () => {
  const build = deferred<Response>();
  transport.mockImplementation((url: unknown) => String(url).endsWith("/a/build") ? build.promise : Promise.resolve(json(rows)));
  const view = render(<ApplicationView onToggleSidebar={() => {}} />);
  open(); edit("unconfirmed A"); send();
  select("b"); open(); edit("B is independent");
  view.unmount();
  await act(async () => build.reject(new TypeError("connection lost")));
  render(<ApplicationView onToggleSidebar={() => {}} />); open();
  expect(box().value).toBe("B is independent");
  expect(screen.queryByText(/Outcome unknown/)).toBeNull();
  select("a"); open();
  expect(box().value).toBe("unconfirmed A");
  expect(sessionStorage.getItem('octopus.text-draft.v1:["draft-account","application","a"]')).toBeNull();
  expect(screen.getByText(/Outcome unknown/)).toBeVisible();
  expect(screen.getByLabelText("Send the change request")).not.toBeDisabled();
});

it("lets input before identity confirmation win over saved text and synchronously saves edits and clearing", () => {
  useSessionStore.getState().setIdentity(null);
  const key = 'octopus.text-draft.v1:["draft-account","application","a"]';
  sessionStorage.setItem(key, "old saved A");
  render(<ApplicationView onToggleSidebar={() => {}} />); open(); edit("typed before identity");
  act(() => useSessionStore.getState().setIdentity({ user_id: "draft-account", label: "Draft account", is_admin: false }));
  expect(box().value).toBe("typed before identity");
  expect(sessionStorage.getItem(key)).toBe("typed before identity");
  edit("");
  expect(sessionStorage.getItem(key)).toBeNull();
});

it.each(["logout", "different identity"])("clears saved entries for unopened Apps on %s, without account ABA revival", mode => {
  sessionStorage.setItem('octopus.text-draft.v1:["draft-account","application","unopened"]', "private unopened");
  render(<ApplicationView onToggleSidebar={() => {}} />); open(); edit("private A");
  act(() => {
    if (mode === "logout") useSessionStore.getState().setToken("");
    else useSessionStore.getState().setIdentity({ user_id: "other-account", label: "Other", is_admin: false });
  });
  expect(Object.keys(sessionStorage).filter(key => key.startsWith("octopus.text-draft.v1:"))).toEqual([]);
  act(() => {
    useSessionStore.getState().setToken("draft-token");
    useSessionStore.getState().setIdentity({ user_id: "draft-account", label: "Draft account", is_admin: false });
    useSessionStore.setState({ applications: rows, activeApplicationId: "a" });
  });
  open(); expect(box().value).toBe("");
});

it("keeps editing and sending available when sessionStorage rejects writes", async () => {
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new DOMException("denied", "SecurityError"); });
  render(<ApplicationView onToggleSidebar={() => {}} />); open(); edit("keep this text");
  expect(box().value).toBe("keep this text");
  expect(screen.getByText(/Text draft could not be saved/)).toBeVisible();
  send();
  await waitFor(() => expect(transport.mock.calls.some(([url]) => String(url).endsWith("/a/build"))).toBe(true));
});

it.each(["archive", "delete"])("keeps a late %s error and busy state on the original App", async action => {
  const response = deferred<Response>();
  vi.spyOn(window, "confirm").mockReturnValue(true);
  if (action === "delete") {
    rows[0] = app("a", { deletion: { keep_files: true, error: "unfinished", phase: "files" } });
    useSessionStore.setState({ applications: rows });
  }
  transport.mockImplementation((_url: unknown, init?: RequestInit) => init?.method ? response.promise : Promise.resolve(json(rows)));
  render(<ApplicationView onToggleSidebar={() => {}} />);
  fireEvent.click(action === "archive" ? screen.getByLabelText("Archive this application") : screen.getByText("Retry deletion"));
  select("b"); open(); edit("B while A waits");
  expect(screen.getByLabelText("Send the change request")).not.toBeDisabled();
  await act(async () => response.resolve(json({ detail: `A ${action} denied` }, 403)));
  expect(screen.queryByText(`A ${action} denied`)).toBeNull();
  select("a");
  expect(screen.getByText(`A ${action} denied`)).toBeVisible();
});

it("clears event-confirmed deletion of an unopened App without treating archive as deletion", () => {
  const key = 'octopus.text-draft.v1:["draft-account","application","b"]';
  sessionStorage.setItem(key, "unopened B");
  render(<ApplicationView onToggleSidebar={() => {}} />);
  act(() => applications.receive({ type: "application_archived", application: app("b", { archived: true }) }));
  expect(sessionStorage.getItem(key)).toBe("unopened B");
  act(() => applications.receive({ type: "application_deleted", application_id: "b" }));
  expect(sessionStorage.getItem(key)).toBeNull();
});

it.each([200, 409])("ignores the prior login’s HTTP %s build response after account ABA", async status => {
  const build = deferred<Response>();
  transport.mockImplementation((url: unknown) => String(url).endsWith("/a/build") ? build.promise : Promise.resolve(json(rows)));
  render(<ApplicationView onToggleSidebar={() => {}} />); open(); edit("old account"); send();
  act(() => {
    useSessionStore.getState().setToken("other-token");
    useSessionStore.getState().setIdentity({ user_id: "other", label: "Other", is_admin: false });
    useSessionStore.getState().setToken("draft-token");
    useSessionStore.getState().setIdentity({ user_id: "draft-account", label: "Draft account", is_admin: false });
    useSessionStore.setState({ applications: rows, activeApplicationId: "a" });
  });
  open(); edit("new login draft");
  await act(async () => build.resolve(status === 409 ? json({ detail: "Refused" }, status) : json(app("a", { status: "building" }))));
  expect(sessionStorage.getItem('octopus.text-draft.v1:["draft-account","application","a"]')).toBe("new login draft");
  expect(box().value).toBe("new login draft");
  expect(screen.queryByText(/earlier connection/)).toBeNull();
  expect(screen.getByLabelText("Send the change request")).not.toBeDisabled();
});

it("clears the acknowledged version across a service change while the list confirms the real result", async () => {
  const build = deferred<Response>();
  transport.mockImplementation((url: unknown) => String(url).endsWith("/a/build") ? build.promise : Promise.resolve(json(rows)));
  render(<ApplicationView onToggleSidebar={() => {}} />); open(); edit("A before reconnect"); send();
  act(() => useSessionStore.setState({ dispatchGeneration: "new-service" }));
  rows = [app("a", { status: "building" }), app("b")];
  await act(async () => build.resolve(json(rows[0])));
  expect(screen.queryByRole("textbox")).toBeNull();
  open(); expect(box().value).toBe("");
  await waitFor(() => expect(useSessionStore.getState().applications[0].status).toBe("building"));
});

it("keeps retry after consecutive read and write failures on an App draft", () => {
  const key = 'octopus.text-draft.v1:["draft-account","application","a"]';
  sessionStorage.setItem(key, "Old App edit");
  const getItem = Storage.prototype.getItem;
  const denied = vi.spyOn(Storage.prototype, "getItem").mockImplementation(function (this: Storage, key) {
    if (key.startsWith("octopus.text-draft.v1:")) throw new DOMException("denied", "SecurityError");
    return getItem.call(this, key);
  });
  render(<ApplicationView onToggleSidebar={() => {}} />); open();
  expect(screen.getByText(/draft could not be read/i)).toBeVisible();
  expect(screen.getByRole("button", { name: "Retry draft check" })).toBeVisible();
  const full = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new DOMException("full"); });
  edit("still editable");
  expect(screen.getByText(/could not be saved/i)).toBeVisible();
  expect(screen.getByText(/draft could not be read/i)).toBeVisible();
  denied.mockRestore();
  full.mockRestore();
  fireEvent.click(screen.getByRole("button", { name: "Retry draft check" }));
  expect(box().value).toBe("still editable");
  expect(sessionStorage.getItem(key)).toBe("still editable");
  expect(screen.queryByText(/could not be (read|saved)/i)).toBeNull();
});

it("clears a saved unopened App on confirmed deletion even before identity arrives", async () => {
  useSessionStore.getState().setIdentity(null);
  const key = 'octopus.text-draft.v1:["draft-account","application","b"]';
  sessionStorage.setItem(key, "saved B before reload");
  render(<ApplicationView onToggleSidebar={() => {}} />);
  await act(async () => applications.receive({ type: "application_deleted", application_id: "b" }));
  expect(sessionStorage.getItem(key)).toBeNull();
});
