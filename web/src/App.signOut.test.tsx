import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type {} from "vitest/jsdom";
import App from "./App";
import { mockChatViewport } from "./components/chatViewport.test-support";
import { useSessionStore } from "./stores/sessionStore";
import { deferred } from "./test-support/deferred";
import * as browserLogin from "./lib/browserLoginWrite";

vi.mock("./hooks/useWebSocket", () => ({ useWebSocket: () => ({}) }));

const navigate = vi.fn();
function observeNavigation(error: Error) {
  // JSDOM reports full-document navigation instead of replacing the page.
  if (error.message === "Not implemented: navigation to another Document") navigate();
}

beforeEach(() => {
  mockChatViewport();
  navigate.mockClear();
  jsdom.virtualConsole.on("jsdomError", observeNavigation);
  useSessionStore.getState().setToken("old-token");
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  useSessionStore.getState().setToken("");
  jsdom.virtualConsole.off("jsdomError", observeNavigation);
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

async function beginSignOut() {
  fireEvent.keyDown(screen.getByRole("button", { name: "Account menu" }), { key: "Enter" });
  const signOut = await screen.findByRole("menuitem", { name: "Sign out" });
  vi.useFakeTimers({ toFake: ["Date", "setTimeout", "clearTimeout"] });
  fireEvent.click(signOut);
}

it.each(["getItem", "setItem", "transaction"] as const)("explains %s failure after revocation and keeps shared credentials", async fault => {
  let revoked = false;
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const { pathname } = new URL(String(input), location.origin);
    if (pathname === "/api/auth/state") return Response.json({ accounts_exist: true });
    if (pathname === "/api/auth/identity") return revoked ? new Response(null, { status: 401 })
      : Response.json({ user_id: "old-user", label: "Original account", is_admin: false });
    return Response.json([]);
  }));
  render(<App />);
  await screen.findByText("Original account");
  revoked = true;
  const deny = () => { throw new Error("denied"); };
  const blocked = fault === "transaction"
    ? vi.spyOn(browserLogin, "withBrowserLoginWrite").mockImplementation(deny)
    : vi.spyOn(Storage.prototype, fault).mockImplementation(deny);
  try {
    fireEvent.focus(window);
    expect(await screen.findByLabelText("Username")).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent("Enable site storage");
    if (fault !== "getItem") expect(screen.getByRole("alert")).toHaveTextContent("Could not clear the expired sign-in");
    expect(screen.queryByText("Original account")).toBeNull();
    expect(navigate).not.toHaveBeenCalled();
  } finally {
    blocked.mockRestore();
  }
  expect(localStorage.getItem("octopus_token")).toBe("old-token");
  expect(jsdom.cookieJar.getCookieStringSync(`${location.origin}/apps/example/`)).toBe("octopus_app_token=old-token");
  revoked = false;
  await act(async () => { useSessionStore.getState().setToken("new-token"); });
  expect(await screen.findByText("Original account")).toBeVisible();
  await act(async () => { useSessionStore.getState().setToken(""); });
  expect(await screen.findByLabelText("Username")).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("keeps the shared login when its storage event arrives after the old sign out", async () => {
  const logout = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const { pathname } = new URL(String(input), window.location.origin);
    if (pathname === "/api/auth/logout") return logout.promise;
    if (pathname === "/api/auth/identity") {
      const isNew = new Headers(init?.headers).get("Authorization") === "Bearer new-token";
      return Response.json({ user_id: isNew ? "new" : "old", label: isNew ? "New account" : "Original account" });
    }
    return Response.json([]);
  }));
  render(<App />);
  await screen.findByText("Original account");
  await beginSignOut();

  // The other tab commits before this document processes its storage event.
  localStorage.setItem("octopus_token", "new-token");
  document.cookie = "octopus_app_token=new-token; Path=/apps";
  await completeLogout(logout, "success");

  expect(localStorage.getItem("octopus_token")).toBe("new-token");
  expect(jsdom.cookieJar.getCookieStringSync(`${window.location.origin}/apps/example/`)).toBe("octopus_app_token=new-token");
  expect(navigate).not.toHaveBeenCalled();
  expect(screen.getByText("New account")).toBeVisible();
});

it("keeps the shared login when its storage event arrives after a previous sign-in response", async () => {
  useSessionStore.getState().setToken("");
  const signIn = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const { pathname } = new URL(String(input), window.location.origin);
    if (pathname === "/api/auth/state") return Response.json({ accounts_exist: true });
    if (pathname === "/api/auth/login") return signIn.promise;
    if (pathname === "/api/auth/identity") return Response.json({ user_id: "new", label: "New account" });
    return Response.json([]);
  }));
  render(<App />);
  fireEvent.change(await screen.findByLabelText("Username"), { target: { value: "reader" } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: "secret" } });
  fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
  expect(screen.getByRole("button", { name: "Sign in" })).toBeDisabled();

  localStorage.setItem("octopus_token", "new-token");
  document.cookie = "octopus_app_token=new-token; Path=/apps";
  await act(async () => signIn.resolve(Response.json({ token: "late-token" })));

  expect(localStorage.getItem("octopus_token")).toBe("new-token");
  expect(jsdom.cookieJar.getCookieStringSync(`${window.location.origin}/apps/example/`)).toBe("octopus_app_token=new-token");
  expect(screen.getByText("New account")).toBeVisible();
});

type LogoutResult = "success" | "network error" | "server error";
async function completeLogout(logout: ReturnType<typeof deferred<Response>>, result: LogoutResult) {
  await act(async () => {
    if (result === "network error") logout.reject(new TypeError("Network failure"));
    else logout.resolve(new Response(null, { status: result === "success" ? 204 : 503 }));
  });
}

it.each([
  ["new-token", "success"],
  ["new-token", "network error"],
  ["new-token", "timeout"],
  ["old-token", "success"],
  ["old-token", "network error"],
  ["old-token", "timeout"],
] as const)("preserves the new login and draft for %s when the old logout ends with %s", async (nextToken, result) => {
  const oldLogout = deferred<Response>();
  let revoked = false;
  let signedIn = false;
  const fetcher = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const { pathname } = new URL(String(input), window.location.origin);
    if (pathname === "/api/auth/logout") {
      revoked = true;
      return oldLogout.promise;
    }
    if (pathname === "/api/auth/identity") {
      const bearer = new Headers(init?.headers).get("Authorization");
      if (bearer === "Bearer old-token" && revoked && !signedIn) return new Response(null, { status: 401 });
      return Response.json({
        user_id: signedIn ? "new-user" : "old-user",
        label: signedIn ? "New account" : "Original account",
        is_admin: false,
      });
    }
    if (pathname === "/api/auth/state") return Response.json({ accounts_exist: true });
    if (pathname === "/api/auth/login") {
      signedIn = true;
      return Response.json({ token: nextToken });
    }
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetcher);
  render(<App />);
  await screen.findByText("Original account");
  await beginSignOut();

  await act(async () => { fireEvent.focus(window); });
  expect(jsdom.cookieJar.getCookieStringSync(`${window.location.origin}/apps/example/`)).toBe("");
  fireEvent.change(screen.getByLabelText("Username"), { target: { value: "reader" } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: "secret" } });
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Sign in" })); });
  expect(screen.getByText("New account")).toBeVisible();

  act(() => useSessionStore.getState().setActiveSessionId("new-chat"));
  fireEvent.change(screen.getByPlaceholderText("Send a message…"), { target: { value: "New draft" } });
  expect(screen.getByPlaceholderText("Send a message…")).toHaveValue("New draft");

  if (result === "timeout") {
    await act(() => vi.advanceTimersByTimeAsync(30_000));
    expect(screen.getByText("New account")).toBeVisible();
    expect(screen.getByPlaceholderText("Send a message…")).toHaveValue("New draft");
    await completeLogout(oldLogout, "network error");
  } else {
    await completeLogout(oldLogout, result);
  }

  expect(screen.getByText("New account")).toBeVisible();
  expect(screen.getByPlaceholderText("Send a message…")).toHaveValue("New draft");
  expect(localStorage.getItem("octopus_token")).toBe(nextToken);
  expect(navigate).not.toHaveBeenCalled();
});

it.each(["success", "network error", "server error", "timeout"] as const)("signs out the current login on %s", async (result) => {
  const logout = deferred<Response>();
  const fetcher = vi.fn<typeof globalThis.fetch>(async (input) => {
    const { pathname } = new URL(String(input), window.location.origin);
    if (pathname === "/api/auth/logout") return logout.promise;
    if (pathname === "/api/auth/state") return Response.json({ accounts_exist: true });
    if (pathname === "/api/auth/identity") {
      return Response.json({ user_id: "old-user", label: "Original account", is_admin: false });
    }
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetcher);
  render(<App />);
  await screen.findByText("Original account");
  await beginSignOut();
  expect(screen.getByText("Original account")).toBeVisible();
  expect(navigate).not.toHaveBeenCalled();

  if (result === "timeout") {
    await act(() => vi.advanceTimersByTimeAsync(29_999));
    expect(screen.getByText("Original account")).toBeVisible();
    await act(() => vi.advanceTimersByTimeAsync(1));
  } else {
    await completeLogout(logout, result);
  }

  expect(screen.getByLabelText("Username")).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
  expect(localStorage.getItem("octopus_token")).toBe("");
  expect(jsdom.cookieJar.getCookieStringSync(`${window.location.origin}/apps/example/`)).toBe("");
  if (result === "timeout") await completeLogout(logout, "success");
  expect(navigate).toHaveBeenCalledTimes(1);
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith("/api/auth/logout"))).toEqual([[
    `${window.location.origin}/api/auth/logout`,
    { method: "POST", headers: { Authorization: "Bearer old-token" }, keepalive: true },
  ]]);
});
