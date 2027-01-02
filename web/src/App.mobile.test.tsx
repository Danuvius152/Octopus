import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import App from "./App";
import { DESKTOP_SIDEBAR_MEDIA, isMobileDrawerViewport } from "./lib/layoutBreakpoint";
import { useSessionStore } from "./stores/sessionStore";

function installMatchMedia(initialDesktop: boolean) {
  let matches = initialDesktop;
  const listeners = new Set<(event: MediaQueryListEvent) => void>();
  const mock = vi.fn((query: string) => ({
    get matches() {
      return query === DESKTOP_SIDEBAR_MEDIA ? matches : false;
    },
    media: query,
    onchange: null,
    addEventListener: (_type: string, cb: (event: MediaQueryListEvent) => void) => {
      listeners.add(cb);
    },
    removeEventListener: (_type: string, cb: (event: MediaQueryListEvent) => void) => {
      listeners.delete(cb);
    },
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => true,
  }));
  vi.stubGlobal("matchMedia", mock);
  return {
    setDesktop(next: boolean) {
      matches = next;
      const event = { matches: next, media: DESKTOP_SIDEBAR_MEDIA } as MediaQueryListEvent;
      for (const listener of [...listeners]) listener(event);
    },
  };
}

class FakeWebSocket {
  static readonly OPEN = 1;
  readyState = FakeWebSocket.OPEN;
  onopen: (() => void) | null = null;
  onmessage: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: (() => void) | null = null;
  close() {}
  send() {}
}

beforeEach(() => {
  vi.stubGlobal("WebSocket", FakeWebSocket);
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    const path = new URL(url).pathname;
    if (path === "/api/auth/identity") return Response.json({ user_id: "u1", label: "Owner", is_admin: true });
    if (path === "/api/backends") return Response.json({ supported: ["codex"], available: ["codex"], default: "codex", labels: { codex: "Codex" }, tool_policy: {}, idle_policy: {}, overall_limit_seconds: null });
    return Response.json([]);
  }));
  useSessionStore.setState({
    ...useSessionStore.getInitialState(),
    token: "tok-mobile",
    accountGeneration: useSessionStore.getState().accountGeneration + 1,
    sidebarOpen: false,
    mainView: "chat",
  });
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it("closes sidebarOpen when crossing to desktop and does not reopen when resizing back to mobile", () => {
  const media = installMatchMedia(false);
  expect(isMobileDrawerViewport()).toBe(true);
  render(<App />);
  act(() => useSessionStore.getState().setSidebarOpen(true));
  expect(useSessionStore.getState().sidebarOpen).toBe(true);

  act(() => media.setDesktop(true));
  expect(useSessionStore.getState().sidebarOpen).toBe(false);
  expect(isMobileDrawerViewport()).toBe(false);

  act(() => media.setDesktop(false));
  expect(useSessionStore.getState().sidebarOpen).toBe(false);
});

it("closes mobile drawer when opening Settings, Archived sessions, or File viewer, and restores focus to menu button on close", async () => {
  installMatchMedia(false);
  render(<App />);

  // Grab menu button before opening the modal (Radix marks background aria-hidden while open)
  const menuBtn = screen.getByRole("button", { name: "Toggle sidebar" });
  vi.spyOn(menuBtn, "getClientRects").mockReturnValue([new DOMRect(0, 0, 32, 32)] as unknown as DOMRectList);

  // Open Settings from drawer account menu
  act(() => useSessionStore.getState().setSidebarOpen(true));
  fireEvent.pointerDown(screen.getByRole("button", { name: "Account menu" }));
  fireEvent.click(await screen.findByText("Settings"));
  await screen.findByRole("dialog");
  expect(useSessionStore.getState().sidebarOpen).toBe(false);

  // Close Settings and verify focus target falls back to visible menu button / main area
  fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  await waitFor(() => expect(document.activeElement).toBe(menuBtn));

  // Open File viewer while drawer is open
  act(() => useSessionStore.getState().setSidebarOpen(true));
  act(() => useSessionStore.getState().openViewer("s1", "README.md", { mode: "edit" }));
  expect(useSessionStore.getState().sidebarOpen).toBe(false);
  act(() => useSessionStore.getState().closeViewer());
  await waitFor(() => expect(document.activeElement).toBe(menuBtn));
});

it("cancels focus restoration when view changes in the same frame as closing a drawer modal", async () => {
  installMatchMedia(false);
  render(<App />);
  const menuBtn = screen.getByRole("button", { name: "Toggle sidebar" });
  vi.spyOn(menuBtn, "getClientRects").mockReturnValue([new DOMRect(0, 0, 32, 32)] as unknown as DOMRectList);

  act(() => useSessionStore.getState().setSidebarOpen(true));
  fireEvent.pointerDown(screen.getByRole("button", { name: "Account menu" }));
  fireEvent.click(await screen.findByText("Archived sessions"));
  await screen.findByRole("dialog");
  expect(useSessionStore.getState().sidebarOpen).toBe(false);

  // Close dialog and navigate away before next animation frame
  act(() => {
    fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
    useSessionStore.getState().openManage("connectors");
  });
  await new Promise((resolve) => requestAnimationFrame(() => resolve(undefined)));
  expect(document.activeElement).not.toBe(menuBtn);
});
