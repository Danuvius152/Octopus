import { expect, test as base, type Request } from "@playwright/test";
import { cleanupAccount, createTestAccount } from "./account-resources";
import { PROVISIONING_ACCOUNT, setCurrentAccount, type TestAccount } from "./current-account";
import { OFFLINE_VITE_HMR_PATH } from "./vite-hmr";

export { expect };
export type { APIRequestContext, Page, WebSocketRoute } from "@playwright/test";

// Offline pages and popups use local servers or explicit mocked responses.
// A new external asset must not silently turn the UI suite into a download job.
export const browserTest = base.extend<{ expectedBlockedHttp: Set<string>; _offlineNetwork: void }>({
  expectedBlockedHttp: async ({ context: _context }, provide) => { await provide(new Set()); },
  _offlineNetwork: [async ({ context, baseURL, expectedBlockedHttp }, use) => {
    const offline = process.env.OCTOPUS_E2E_MODE === "offline";
    const pattern = /^https?:\/\//;
    const mock = process.env.OCTOPUS_E2E_SCOPE === "mock";
    if (mock) {
      if (!offline || !baseURL) throw new Error("The mock project requires an offline Vite origin");
      const { origin } = new URL(baseURL);
      const viteRequests = new WeakSet<Request>();
      context.on("response", (response) => {
        // Vite serves real files in this scope and returns an error for a
        // missing resource. Responses from explicitly mocked routes may fail.
        const request = response.request();
        if (viteRequests.has(request) && response.status() >= 400) {
          const { pathname } = new URL(request.url());
          expect.soft(false, `Unexpected mock HTTP resource: ${pathname} (HTTP ${response.status()})`).toBe(true);
        }
      });
      await context.route(pattern, async (route) => {
        const request = route.request();
        const url = new URL(request.url());
        const type = request.resourceType();
        const backendPath = /^\/(?:api|apps|health|ws)(?:\/|$)/.test(url.pathname);
        // Vite's editor middleware handles its mount before static files.
        const viteEditor = /^\/__open-in-editor(?:[/.]|$)/i.test(url.pathname);
        // PDF.js fetches local fonts, maps and WASM. Other programmatic
        // requests in mock specs require an explicit response.
        const asset = (type !== "fetch" && type !== "xhr") || url.pathname.startsWith("/assets/pdfjs-");
        if (url.origin === origin && request.method() === "GET" && !backendPath && !viteEditor && asset) {
          viteRequests.add(request);
          await route.fallback();
          return;
        }
        if (!expectedBlockedHttp.delete(url.href)) {
          expect.soft(false, `Unexpected mock HTTP request: ${request.method()} ${url.origin}${url.pathname}`).toBe(true);
        }
        await route.abort("blockedbyclient");
      });
      const socketOrigin = origin.replace(/^http/, "ws");
      await context.routeWebSocket((url) => url.origin !== socketOrigin || url.pathname !== OFFLINE_VITE_HMR_PATH, async (socket) => {
        expect.soft(false, `Unexpected mock WebSocket: ${new URL(socket.url()).pathname}`).toBe(true);
        await socket.close({ code: 1008 });
      });
    } else if (offline) {
      await context.route(pattern, (route) => {
        const host = new URL(route.request().url()).hostname;
        return host === "localhost" || host === "127.0.0.1" || host === "[::1]"
          ? route.fallback()
          : route.abort("blockedbyclient");
      });
    }
    await use();
    // Keep the mock guard active until Playwright closes the context.
    if (offline && !mock) await context.unroute(pattern);
  }, { auto: true }],
});

export const test = browserTest.extend<{ account: TestAccount | undefined }>({
  account: [async ({ request }, runTest, testInfo) => {
    // These stories provision their own first account on the empty accounts
    // backend. No main server or provisioning administrator is needed.
    if (/\/accounts[^/]*\.spec\.ts$/.test(testInfo.file)) {
      if (testInfo.project.name !== "installation" || process.env.OCTOPUS_E2E_SCOPE !== "accounts") {
        throw new Error("First-account stories require the empty installation scope");
      }
      await runTest(undefined);
      return;
    }
    const admin = process.env.OCTOPUS_E2E_ACCOUNT_TOKEN;
    if (!admin) throw new Error("Missing runner provisioning account");
    // Only connector writes require the seeded administrator. Monitor reads
    // global metrics as an administrator but never mutates installation state.
    const installationAdmin = /\/connectors\.spec\.ts$/.test(testInfo.file);
    const adminReader = /\/monitor\.spec\.ts$/.test(testInfo.file);
    if (installationAdmin && testInfo.project.name !== "installation") throw new Error("Installation writes require the exclusive project");
    const account = installationAdmin || adminReader
      ? { ...PROVISIONING_ACCOUNT, token: admin, user_id: process.env.OCTOPUS_E2E_ACCOUNT_ID! }
      : await createTestAccount(request, admin);
    setCurrentAccount(account);
    await testInfo.attach("account-owner", { body: JSON.stringify({ user_id: account.user_id, username: account.username }), contentType: "application/json" });
    await runTest(account);
    setCurrentAccount(undefined);
    if (!installationAdmin && !adminReader) {
      try { await cleanupAccount(request, account); }
      catch (error) {
        await testInfo.attach("cleanup-error", { body: String(error), contentType: "text/plain" });
        throw error;
      }
    }
  }, { auto: true, timeout: 30_000 }],
});
