import { afterEach, expect, it, vi } from "vitest";

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
});

it("opens without shared storage, keeps local preferences and resumes account projection when readable", async () => {
  const area = window.localStorage;
  area.setItem("octopus_token", "previous");
  const denied = () => { throw new DOMException("Storage unavailable", "SecurityError"); };
  const access = vi.spyOn(window, "localStorage", "get").mockImplementation(denied);
  const { useSessionStore, readBrowserToken, initializeBrowserLogin, commitBrowserLogin } = await import("./sessionStore");
  const state = useSessionStore.getState;
  expect(readBrowserToken()).toBeNull();
  const cookie = vi.spyOn(document, "cookie", "set");
  await initializeBrowserLogin();
  expect(state()).toMatchObject({ token: "", sidebarCollapsed: false, showDelegations: false });
  state().setShowDelegations(true);
  state().setSidebarCollapsed(true);
  expect(state()).toMatchObject({ sidebarCollapsed: true, showDelegations: true });
  const notify = () => window.dispatchEvent(new StorageEvent("storage", {
    storageArea: area, key: "octopus_token", newValue: "outdated",
  }));
  notify();
  access.mockRestore();
  const read = vi.spyOn(Storage.prototype, "getItem").mockImplementation(denied);
  await expect(commitBrowserLogin("replacement", undefined, "")).rejects.toThrow();
  notify();
  expect(state().token).toBe("");
  expect(cookie).not.toHaveBeenCalled();
  read.mockRestore();
  expect(readBrowserToken()).toBe("previous");
  notify();
  expect(state()).toMatchObject({ token: "previous", accountGeneration: 1, sidebarCollapsed: true, showDelegations: true });
  area.setItem("octopus_token", "other");
  const blocked = vi.spyOn(Storage.prototype, "getItem").mockImplementation(denied);
  notify();
  expect(state()).toMatchObject({ token: "", accountGeneration: 2 });
  expect(cookie).not.toHaveBeenCalled();
  blocked.mockRestore();
  window.dispatchEvent(new Event("focus"));
  expect(state()).toMatchObject({ token: "other", accountGeneration: 3 });
  area.clear();
  window.dispatchEvent(new StorageEvent("storage", { storageArea: area, key: null }));
  expect(state()).toMatchObject({ token: "", accountGeneration: 4 });
});

it("does not expire an application cookie if storage becomes unreadable during startup", async () => {
  const { initializeBrowserLogin, useSessionStore } = await import("./sessionStore");
  localStorage.setItem("octopus_token", "shared");
  useSessionStore.setState({ token: "shared" });
  const cookie = vi.spyOn(document, "cookie", "set");
  vi.spyOn(Storage.prototype, "getItem")
    .mockReturnValueOnce("shared")
    .mockImplementation(() => { throw new DOMException("denied", "SecurityError"); });
  await initializeBrowserLogin();
  expect(useSessionStore.getState().token).toBe("");
  expect(cookie).not.toHaveBeenCalled();
});
