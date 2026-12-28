import { existsSync, mkdirSync, unlinkSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { mergeTests } from "@playwright/test";
import { ACCOUNT_API, cleanupAccount, createTestAccount } from "./account-resources";
import { httpCacheTest } from "./browser-http-cache";
import { enterAccountCredentials, type TestAccount } from "./current-account";
import { expect, test, type APIRequestContext, type Page, type WebSocketRoute } from "./test";

const twoAccounts = test.extend<{ otherAccount: TestAccount }>({
  otherAccount: async ({ request }, provide) => {
    const admin = process.env.OCTOPUS_E2E_ACCOUNT_TOKEN;
    if (!admin) throw new Error("Missing runner provisioning account");
    const account = await createTestAccount(request, admin);
    try { await provide(account); }
    finally { await cleanupAccount(request, account); }
  },
});

type TestApplication = {
  id: string;
  name: string;
  agent_id: string;
  app_dir: string;
  status: string;
};

const bearerHeaders = (token: string) => ({ Authorization: `Bearer ${token}` });
const applicationRow = (page: Page, app: TestApplication) => page.locator(".application-item", { hasText: app.name });
const browserToken = (page: Page) => page.evaluate(() => localStorage.getItem("octopus_token"));

async function createFileApplication(request: APIRequestContext, owner: TestAccount, name: string) {
  const headers = bearerHeaders(owner.token);
  const agents = await request.get(`${ACCOUNT_API}/agents`, { headers });
  expect(agents.ok()).toBeTruthy();
  const [agent] = await agents.json() as { id: string }[];
  const created = await request.post(`${ACCOUNT_API}/applications`, {
    headers, data: { name, description: "Offline login fixture", agent_id: agent.id },
  });
  expect(created.status()).toBe(201);
  const app = await created.json() as TestApplication;
  writeFileSync(join(app.app_dir, "index.html"), '<link rel="icon" href="logo.svg"><h1>Loading</h1><script src="message.js"></script>');
  writeFileSync(join(app.app_dir, "message.js"), `document.querySelector("h1").textContent = ${JSON.stringify(name)};`);
  writeFileSync(join(app.app_dir, "logo.svg"), '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12"><rect width="12" height="12"/></svg>');
  const url = `${ACCOUNT_API}/applications/${app.id}`;
  await expect.poll(async () => ((await (await request.get(url, { headers })).json()) as TestApplication).status).not.toBe("building");
  const patched = await request.patch(url, { headers, data: { entrypoint: "index.html" } });
  expect(patched.ok()).toBeTruthy();
  expect(await patched.json()).toMatchObject({ status: "ready", icon_src: "logo.svg" });
  return app;
}

async function signIn(page: Page, credentials?: TestAccount) {
  await expect(page.locator("#username")).toBeVisible();
  await enterAccountCredentials(page, credentials);
  await expect(page.locator(".agent-list-header")).toBeVisible();
}

async function signOut(page: Page) {
  await page.locator("button.btn-account").click();
  await page.locator(".menu-sign-out").click();
}

async function applicationCookie(page: Page) {
  const cookies = await page.context().cookies(new URL("/apps/example/", page.url()).href);
  return cookies.find((cookie) => cookie.name === "octopus_app_token")?.value;
}

async function holdBrowserLoginWrites(page: Page) {
  await page.evaluate(() => new Promise<void>((resolve, reject) => {
    const opening = indexedDB.open("octopus-login", 1);
    opening.onupgradeneeded = () => opening.result.createObjectStore("writes");
    opening.onerror = () => reject(opening.error);
    opening.onsuccess = () => {
      const database = opening.result;
      const transaction = database.transaction("writes", "readwrite");
      transaction.oncomplete = () => database.close();
      transaction.onabort = () => {
        database.close();
        reject(transaction.error);
      };
      const store = transaction.objectStore("writes");
      let holding = true;
      window.addEventListener("release-e2e-login-write", () => { holding = false; }, { once: true });
      const keepPending = () => {
        if (holding) store.get("writes").onsuccess = keepPending;
      };
      store.get("writes").onsuccess = () => {
        keepPending();
        resolve();
      };
    };
  }));
  return async () => page.evaluate(() => window.dispatchEvent(new Event("release-e2e-login-write")));
}

twoAccounts("late sign-in in one tab preserves the credentials and draft in another", async ({ page, context, request, otherAccount }) => {
  const currentApp = await createFileApplication(request, otherAccount, "App after sign-in");
  await context.addInitScript(() => {
    Object.defineProperty(navigator, "locks", { value: undefined });
  });
  const second = await context.newPage();
  await page.addInitScript(() => {
    window.addEventListener("storage", (event) => {
      if (event.key === "octopus_token") event.stopImmediatePropagation();
    }, { capture: true });
  });
  await page.goto("/");
  expect(await page.evaluate(() => Boolean(navigator.locks))).toBe(false);
  let release!: () => void;
  let received!: () => void;
  const pending = new Promise<void>((resolve) => { received = resolve; });
  const gate = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/api/auth/login", async (route) => {
    const response = await route.fetch();
    received();
    await gate;
    await route.fulfill({ response });
  }, { times: 1 });
  try {
    await enterAccountCredentials(page);
    await pending;
    await second.goto("/");
    await signIn(second, otherAccount);
    await applicationRow(second, currentApp).click();
    await second.locator(".btn-application-iterate").click();
    const draft = second.getByPlaceholder(/^Ask .* for a change/);
    await draft.fill("Draft written in the newer account");
    const current = await browserToken(second);

    const oldResponse = page.waitForResponse("**/api/auth/login");
    release();
    expect((await oldResponse).status()).toBe(200);
    await expect(page.locator(".account-handle")).toHaveText(otherAccount.username);
    expect(current && await browserToken(page) === current && await applicationCookie(page) === current).toBeTruthy();
    await expect(draft).toHaveValue("Draft written in the newer account");
    await expect(second.frameLocator(".application-frame").getByRole("heading")).toHaveText(currentApp.name);
  } finally {
    release();
    await second.close();
  }
});

twoAccounts("late logout in one tab preserves the other tab's login and application", async ({ page, context, request, account, otherAccount }) => {
  if (!account) throw new Error("Missing test account");
  const formerApp = await createFileApplication(request, account, "Original account application");
  const currentApp = await createFileApplication(request, otherAccount, "New account application");
  writeFileSync(join(currentApp.app_dir, ".offline-test-backend"), "");
  const headers = bearerHeaders(otherAccount.token);
  const workspace = await request.get(`${ACCOUNT_API}/auth/workspace`, { headers });
  expect(workspace.ok()).toBeTruthy();
  const vault = join((await workspace.json()).workspace, "test-vault");
  mkdirSync(vault);
  const configured = await request.put(`${ACCOUNT_API}/wiki/config`, {
    headers, data: { root: vault, curator_agent_id: currentApp.agent_id, app_id: currentApp.id },
  });
  expect(configured.ok()).toBeTruthy();

  // Hold notifications for these documents so both the old view and the
  // already-open login form survive the intervening storage write.
  await context.addInitScript(() => {
    window.addEventListener("storage", (event) => {
      if (event.key === "octopus_token" && document.documentElement.dataset.observeLogin !== "true") {
        event.stopImmediatePropagation();
      }
    }, { capture: true });
  });
  const second = await context.newPage();
  await second.goto("/");
  await expect(second.locator("#username")).toBeVisible();
  await page.goto("/");
  await signIn(page);
  await expect(applicationRow(page, formerApp).locator("img")).toHaveJSProperty("naturalWidth", 12);
  const original = await browserToken(page);
  expect(original).toBeTruthy();

  let release!: () => void;
  const gate = new Promise<void>((resolve) => { release = resolve; });
  let releaseWriter: (() => Promise<boolean>) | undefined;
  await page.route("**/api/auth/logout", async (route) => {
    await gate;
    await route.continue();
  }, { times: 1 });
  try {
    const pending = page.waitForRequest("**/api/auth/logout");
    await signOut(page);
    expect((await pending).headers().authorization === `Bearer ${original}`).toBe(true);

    await signIn(second, otherAccount);
    await applicationRow(second, currentApp).click();
    const frame = second.frameLocator(".application-frame");
    await expect(frame.getByRole("heading")).toHaveText(currentApp.name);
    const next = await browserToken(second);
    expect(next && next !== original).toBeTruthy();
    expect(await applicationCookie(second) === next).toBe(true);
    await second.locator(".btn-application-iterate").click();
    const draft = second.getByPlaceholder(/^Ask .* for a change/);
    await draft.fill("Keep this application draft");

    // Receive the old response while the login transaction is held elsewhere.
    // The first tab still has the exact stale projection that used to write
    // its bearer again when mounting the original application's header icon.
    releaseWriter = await holdBrowserLoginWrites(second);
    const receipt = page.waitForResponse("**/api/auth/logout");
    release();
    expect((await receipt).status()).toBe(204);
    await applicationRow(page, formerApp).click();
    await expect(page.locator(".application-frame")).toBeVisible();
    expect(await applicationCookie(second) === next).toBe(true);

    await releaseWriter();
    releaseWriter = undefined;
    await expect(page.locator(".account-handle")).toHaveText(otherAccount.username);
    await expect(applicationRow(page, formerApp)).toHaveCount(0);
    expect(await browserToken(second) === next).toBe(true);
    expect(await applicationCookie(second) === next).toBe(true);
    await expect(draft).toHaveValue("Keep this application draft");

    const currentReads = await frame.locator("body").evaluate(async (_, token) => {
      localStorage.setItem("test-app-setting", "saved by the application");
      const [asset, backend, agent, wiki, identity] = await Promise.all([
        fetch("message.js"), fetch("api/ping"), fetch("agent/agents"), fetch("wiki/info"),
        fetch("/api/auth/identity", { headers: { Authorization: `Bearer ${token}` } }),
      ]);
      return { statuses: [asset.status, backend.status, agent.status, wiki.status, identity.status], backend: await backend.text() };
    }, next);
    expect(currentReads).toEqual({ statuses: [200, 200, 200, 200, 200], backend: "Offline application backend" });
    expect(await second.evaluate(() => localStorage.getItem("test-app-setting"))).toBe("saved by the application");
    expect((await request.get(`${ACCOUNT_API}/auth/identity`, { headers: bearerHeaders(original!) })).status()).toBe(401);

    await page.evaluate(() => { document.documentElement.dataset.observeLogin = "true"; });
    await signOut(second);
    await expect(second.locator("#username")).toBeVisible();
    await expect(page.locator("#username")).toBeVisible();
    expect(await applicationCookie(page)).toBeUndefined();
    await signIn(second, otherAccount);
    await expect(page.locator(".account-handle")).toHaveText(otherAccount.username);
    await signOut(second);
    await expect(second.locator("#username")).toBeVisible();
  } finally {
    release();
    await releaseWriter?.();
    await second.close();
  }
});

test("restored login serves the first file icon and an entrypoint patch keeps the open frame", async ({ page, context, request, account, baseURL }) => {
  if (!account || !baseURL) throw new Error("Missing test account or browser origin");
  const app = await createFileApplication(request, account, "Original application view");
  const appPath = `/apps/${app.id}/`;
  writeFileSync(join(app.app_dir, ".offline-test-backend"), "");
  writeFileSync(join(app.app_dir, "alternate.html"), '<link rel="icon" href="alternate.svg"><h1>Alternate entrypoint</h1>');
  writeFileSync(join(app.app_dir, "alternate.svg"), '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14"/>');

  // Hold the same database transaction that the SPA uses to restore its
  // cookie. A second document can open the database and must await its turn.
  const writer = await context.newPage();
  try {
    await writer.goto("/favicon.svg");
    await writer.evaluate((token) => {
      localStorage.setItem("octopus_token", token);
      document.cookie = "octopus_app_token=stale-fixture-token; Path=/apps";
    }, account.token);
    await holdBrowserLoginWrites(writer);
    await page.addInitScript(() => {
      const transaction = IDBDatabase.prototype.transaction;
      IDBDatabase.prototype.transaction = function (...args) {
        const result = transaction.apply(this, args);
        if (this.name === "octopus-login" && result.mode === "readwrite") {
          document.documentElement.dataset.loginQueued = "true";
        }
        return result;
      };
    });
    await page.goto("/");
    await expect(page.locator("html")).toHaveAttribute("data-login-queued", "true");
    expect(await applicationCookie(page)).toBe("stale-fixture-token");
    await expect(page.locator(".agent-list-header")).toHaveCount(0);
  } finally {
    await writer.close();
  }
  const row = applicationRow(page, app);
  await expect(row.locator("img")).toHaveJSProperty("naturalWidth", 12);

  const appTab = await context.newPage();
  try {
    expect((await appTab.goto(new URL(appPath, baseURL).href))?.status()).toBe(200);
    await expect(appTab.getByRole("heading")).toHaveText(app.name);
  } finally {
    await appTab.close();
  }

  await row.click();
  const frame = page.frameLocator(".application-frame");
  await expect(frame.getByRole("heading")).toHaveText(app.name);
  const release = () => writeFileSync(join(app.app_dir, "release-held-request"), "");
  const updateEntrypoint = (entrypoint: string) => request.patch(`${ACCOUNT_API}/applications/${app.id}`, {
    headers: bearerHeaders(account.token), data: { entrypoint },
  });
  try {
    await frame.locator("body").evaluate((body) => {
      const result = document.createElement("output");
      body.append(result);
      void fetch("api/held").then((response) => response.text()).then((message) => {
        result.textContent = message;
      });
    });
    await expect.poll(() => existsSync(join(app.app_dir, "held-request-entered"))).toBe(true);
    const patched = await updateEntrypoint("alternate.html");
    expect(patched.ok()).toBeTruthy();
    await expect(row.locator("img")).toHaveJSProperty("naturalWidth", 14);
    await expect(frame.getByRole("heading")).toHaveText(app.name);
    const unavailable = await updateEntrypoint("missing.html");
    expect(await unavailable.json()).toMatchObject({ status: "failed" });
    await expect(page.getByRole("alert")).toContainText("missing.html");
    await expect(frame.getByRole("heading")).toHaveText(app.name);
    release();
    await expect(frame.locator("output")).toHaveText("Offline application backend");
    await page.getByRole("button", { name: "Reload the app" }).click();
    await expect(page.locator(".application-frame")).toHaveCount(0);

    expect((await updateEntrypoint("alternate.html")).ok()).toBeTruthy();
    await page.getByRole("button", { name: "Reload the app" }).click();
    await expect(frame.getByRole("heading")).toHaveText("Alternate entrypoint");
  } finally {
    release();
  }
});

test("a mounted sidebar row recovers its file icon on path and build version changes", async ({ page, request, account }) => {
  if (!account) throw new Error("Missing test account");
  const app = await createFileApplication(request, account, "File icon recovery");
  const url = `${ACCOUNT_API}/applications/${app.id}`;
  const headers = bearerHeaders(account.token);
  writeFileSync(join(app.app_dir, "logo.svg"), "Unrenderable icon");
  await page.goto("/");
  await signIn(page);
  const row = applicationRow(page, app);
  await expect(row.getByText("🪟")).toBeVisible();
  const originalRow = await row.elementHandle();

  writeFileSync(join(app.app_dir, "new.svg"), '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14"/>');
  writeFileSync(join(app.app_dir, "alternate.html"), '<link rel="icon" href="new.svg">Alternate entrypoint');
  expect((await request.patch(url, { headers, data: { entrypoint: "alternate.html" } })).ok()).toBeTruthy();
  await expect(row.locator("img")).toHaveJSProperty("naturalWidth", 14);

  writeFileSync(join(app.app_dir, "repaired.svg"), "Unrenderable icon");
  writeFileSync(join(app.app_dir, "alternate.html"), '<link rel="icon" href="repaired.svg">Alternate entrypoint');
  expect((await request.patch(url, { headers, data: { entrypoint: "alternate.html" } })).ok()).toBeTruthy();
  await expect(row.getByText("🪟")).toBeVisible();
  writeFileSync(join(app.app_dir, "repaired.svg"), '<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16"/>');
  expect((await request.post(`${url}/build`, { headers, data: { prompt: "Refresh the repaired icon" } })).ok()).toBeTruthy();
  await expect(row.locator("img")).toHaveJSProperty("naturalWidth", 16);
  expect(await originalRow?.evaluate((element) => element.isConnected)).toBe(true);
});

test("reconnecting after a build with a missing entrypoint removes the previous frame", async ({ page, request, account }) => {
  if (!account) throw new Error("Missing test account");
  const app = await createFileApplication(request, account, "Previous application document");
  const url = `${ACCOUNT_API}/applications/${app.id}`;
  const headers = bearerHeaders(account.token);
  let connectedSocket: WebSocketRoute | undefined;
  let allowConnection = true;
  await page.routeWebSocket(/\/ws(?:\?|$)/, async (socket) => {
    if (allowConnection) {
      connectedSocket = socket;
      socket.connectToServer();
    } else {
      await socket.close({ code: 1012 });
    }
  });
  await page.goto("/");
  await signIn(page);
  await applicationRow(page, app).click();
  const frame = page.frameLocator(".application-frame");
  await expect(frame.getByRole("heading")).toHaveText(app.name);

  await expect.poll(() => Boolean(connectedSocket)).toBe(true);
  allowConnection = false;
  await connectedSocket!.close({ code: 1012 });
  unlinkSync(join(app.app_dir, "index.html"));
  expect((await request.post(`${url}/build`, { headers, data: { prompt: "Update the application's entry page" } })).ok()).toBeTruthy();
  await expect.poll(async () => ((await (await request.get(url, { headers })).json()) as TestApplication).status).toBe("failed");
  await expect(frame.getByRole("heading")).toHaveText(app.name);

  allowConnection = true;
  await expect(applicationRow(page, app).locator("[aria-label=unavailable]")).toBeVisible({ timeout: 10_000 });
  await expect(page.locator(".application-frame")).toHaveCount(0);
  await expect(page.getByText(/index\.html is unavailable/)).toBeVisible();
});

for (const outcome of ["offline", "deadline"] as const) {
  test(`application cookie expires when logout is ${outcome}`, async ({ page, request }) => {
    await page.goto("/");
    await signIn(page);
    const original = await browserToken(page);
    expect(original && await applicationCookie(page) === original).toBeTruthy();
    const headers = bearerHeaders(original!);
    let release!: () => void;
    const gate = new Promise<void>((resolve) => { release = resolve; });
    if (outcome === "deadline") await page.clock.install();
    await page.route("**/api/auth/logout", async (route) => {
      if (outcome === "deadline") await gate;
      await route.abort("failed").catch(() => {});
    }, { times: 1 });
    try {
      const pending = page.waitForRequest("**/api/auth/logout");
      await signOut(page);
      await pending;
      if (outcome === "deadline") await page.clock.fastForward(30_000);
      await expect(page.locator("#username")).toBeVisible();
      expect(await browserToken(page)).toBe("");
      expect(await applicationCookie(page)).toBeUndefined();
      expect((await request.get(`${ACCOUNT_API}/auth/identity`, { headers })).status()).toBe(200);
    } finally {
      release();
      await request.post(`${ACCOUNT_API}/auth/logout`, { headers });
    }
  });
}

const cacheTest = mergeTests(twoAccounts, httpCacheTest);

cacheTest("application file icons recheck account access with Chromium caching enabled", async ({ page, request, account, otherAccount, httpCache }, testInfo) => {
  if (!account) throw new Error("Missing test account");
  const app = await createFileApplication(request, account, "File icon access");
  const browserRead = (url: URL) => page.evaluate(async (href) => {
    const response = await fetch(href);
    return { status: response.status, cacheControl: response.headers.get("cache-control"), body: await response.text() };
  }, url.href);
  await page.goto(httpCache.origin.href);
  await signIn(page);

  const control = new URL("/favicon.svg?cache-test=control", httpCache.origin);
  httpCache.cacheResponse(control);
  expect((await browserRead(control)).status).toBe(200);
  expect((await browserRead(control)).status).toBe(200);
  expect(httpCache.networkReads(control)).toBe(1);

  const icon = applicationRow(page, app).locator("img");
  await expect(icon).toHaveJSProperty("naturalWidth", 12);
  const iconUrl = new URL((await icon.getAttribute("src"))!, httpCache.origin);
  const count = httpCache.networkReads(iconUrl);
  const original = await browserRead(iconUrl);
  expect(original).toMatchObject({ status: 200, cacheControl: "no-store" });
  expect(httpCache.networkReads(iconUrl)).toBe(count + 1);

  const signedOut = async () => {
    const originalBearer = await browserToken(page);
    expect(originalBearer).toBeTruthy();
    const response = page.waitForResponse("**/api/auth/logout");
    await signOut(page);
    expect((await response).status()).toBe(204);
    await expect(page.locator("#username")).toBeVisible();
    expect(await applicationCookie(page)).toBeUndefined();
    expect(await browserToken(page)).toBe("");
    expect((await request.get(`${ACCOUNT_API}/auth/identity`, { headers: bearerHeaders(originalBearer!) })).status()).toBe(401);
  };
  await signedOut();
  await signIn(page, otherAccount);
  const beforeOtherAccount = httpCache.networkReads(iconUrl);
  expect((await browserRead(iconUrl)).status).toBe(404);
  expect(httpCache.networkReads(iconUrl)).toBe(beforeOtherAccount + 1);
  await signedOut();
  expect((await browserRead(iconUrl)).status).toBe(401);
  expect(httpCache.networkReads(iconUrl)).toBe(beforeOtherAccount + 2);
  await signIn(page);
  expect(await browserRead(iconUrl)).toEqual(original);
  await expect(icon).toHaveJSProperty("naturalWidth", 12);

  const priorSidebarReads = httpCache.networkReads(iconUrl);
  const sidebarImage = await icon.elementHandle();
  const patched = await request.patch(`${ACCOUNT_API}/applications/${app.id}`, {
    headers: bearerHeaders(account.token), data: { description: "Observe the existing sidebar icon" },
  });
  expect(patched.ok()).toBeTruthy();
  await expect(applicationRow(page, app)).toHaveAttribute("title", `${app.name} — Observe the existing sidebar icon`);
  await expect(icon).toHaveJSProperty("naturalWidth", 12);
  expect(await sidebarImage?.evaluate((image) => image.isConnected)).toBe(true);
  expect(httpCache.networkReads(iconUrl)).toBe(priorSidebarReads);

  const rebuilt = await request.post(`${ACCOUNT_API}/applications/${app.id}/build`, {
    headers: bearerHeaders(account.token), data: { prompt: "Rebuild file icon" },
  });
  expect(rebuilt.ok()).toBeTruthy();
  await expect(icon).not.toHaveAttribute("src", iconUrl.pathname + iconUrl.search);
  await expect(icon).toHaveJSProperty("naturalWidth", 12);
  const refreshedUrl = new URL((await icon.getAttribute("src"))!, httpCache.origin);
  expect(httpCache.networkReads(refreshedUrl)).toBeGreaterThan(0);

  const legacyUrl = new URL(refreshedUrl);
  legacyUrl.searchParams.set("legacy-cache-test", "1");
  httpCache.cacheResponse(legacyUrl, "public, max-age=2");
  expect((await browserRead(legacyUrl)).status).toBe(200);
  expect((await browserRead(legacyUrl)).status).toBe(200);
  expect(httpCache.networkReads(legacyUrl)).toBe(1);
  await signedOut();
  await expect.poll(async () => (await browserRead(legacyUrl)).status).toBe(401);
  expect(httpCache.networkReads(legacyUrl)).toBe(2);

  await testInfo.attach("application-icon-cache-observations", {
    contentType: "application/json",
    body: JSON.stringify({
      controlNetworkReads: httpCache.networkReads(control),
      sidebarMetadataUpdateExtraReads: 0,
      sidebarImageStayedMounted: true,
      rebuiltIconNetworkReads: httpCache.networkReads(refreshedUrl),
      expiredLegacyIconNetworkReads: httpCache.networkReads(legacyUrl),
    }),
  });
});
