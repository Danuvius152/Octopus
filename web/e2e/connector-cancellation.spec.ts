import { enterAccountCredentials } from "./current-account";
import { test, expect, type Page } from "./test";
import { deferred } from "../src/test-support/deferred";

const authorizeUrl = "http://localhost:8765/oauth-test-authorize";

async function prepareLogin(page: Page) {
  // Keep other workers' dispatch generations from retiring the mocked login.
  await page.routeWebSocket("**/ws*", () => {});
  await page.route("**/api/connectors/catalog", (route) => route.fulfill({ json: [{
    kind: "test-provider", display_name: "Local provider", category: "test", allows_multiple: true,
    available: true, scopes: [], custom: false, setup_steps: [], authorize_url: authorizeUrl,
  }] }));
  let starts = 0;
  await page.route("**/api/connectors/oauth/start", (route) => {
    starts++;
    return route.fulfill({ json: { login_id: "local-login", authorize_url: authorizeUrl } });
  });
  await page.goto("/");
  await enterAccountCredentials(page);
  await page.locator(".btn-manage-connectors").click();
  await page.locator(".btn-connector-add").click();
  return () => starts;
}

for (const blocked of [false, true]) {
  test(`OAuth with a null handle completes once via the ${blocked ? "manual link" : "opened tab"}`, async ({ page, context }) => {
    let callbacks = 0;
    let authorizations = 0;
    await context.route(authorizeUrl, route => {
      authorizations++;
      return route.fulfill({ contentType: "text/html", body: '<a href="/oauth-test-callback">Approve</a>' });
    });
    await context.route("**/oauth-test-callback", route => {
      callbacks++;
      return route.fulfill({ body: "Signed in" });
    });
    await page.route(/\/api\/connectors$/, route => route.fulfill({ json: [] }));
    await page.route("**/api/connectors/oauth/status/local-login", route => route.fulfill({
      json: { status: callbacks ? "success" : "processing", installation_id: callbacks ? "saved" : null, message: null },
    }));
    const starts = await prepareLogin(page);
    const handles = await page.evaluateHandle((block) => {
      const open = window.open.bind(window);
      const results: boolean[] = [];
      window.open = (...args) => {
        const tab = block ? null : open(...args);
        results.push(tab === null);
        return tab;
      };
      return results;
    }, blocked);
    const newTab = context.waitForEvent("page");
    await page.getByRole("button", { name: "Connect", exact: true }).click();
    await expect(page.getByText("If the tab didn’t open, use this link.")).toBeVisible();
    await expect(page.getByText(/blocked/i)).toHaveCount(0);
    expect(await handles.jsonValue()).toEqual([true]);
    if (blocked) {
      expect(context.pages()).toHaveLength(1);
      await page.getByRole("link", { name: "Open sign-in page" }).click();
    }
    const tab = await newTab;
    await expect(tab).toHaveURL(authorizeUrl);
    expect(await tab.evaluate(() => [window.opener, document.referrer])).toEqual([null, ""]);
    await tab.getByRole("link", { name: "Approve" }).click();
    await expect(page.getByRole("dialog")).toBeHidden();
    expect(await handles.jsonValue()).toEqual([true]);
    expect([starts(), authorizations, callbacks]).toEqual([1, 1, 1]);
  });
}

for (const scenario of ["cancelled", "success", "success during editing"] as const) {
  test(`OAuth close consumes the authoritative ${scenario} result`, async ({ page, context }) => {
    const status = scenario === "cancelled" ? "cancelled" : "success";
    let installations: Record<string, unknown>[] = [];
    const confirmation = deferred<void>();
    const installationsRead = deferred<void>();
    let holdInstallations = false;
    await context.route("**/oauth-test-authorize", (route) => route.fulfill({ body: "Local OAuth test" }));
    await page.route(/\/api\/connectors$/, async (route) => {
      if (holdInstallations) await installationsRead.promise;
      await route.fulfill({ json: installations });
    });
    await page.route("**/api/connectors/oauth/status/local-login", (route) => route.fulfill({ json: { status: "processing" } }));
    await page.route("**/api/connectors/oauth/cancel", async (route) => {
      await confirmation.promise;
      if (status === "success") {
        installations = [{ id: "saved", kind: "test-provider", label: "Saved local account",
          auth_type: "oauth", scopes: [], needs_reconnect: false, created_at: "2026-10-27T00:00:00Z" }];
        if (scenario === "success during editing") holdInstallations = true;
      }
      await route.fulfill({ json: { status, installation_id: status === "success" ? "saved" : null, message: null } });
    });
    await prepareLogin(page);
    await page.getByRole("button", { name: "Connect", exact: true }).click();
    await expect(page.getByText("Waiting for sign-in…")).toBeVisible();
    await page.getByRole("dialog").getByRole("button", { name: "Close", exact: true }).click();
    await expect(page.getByText("Confirming connection cancellation…")).toBeVisible();
    try {
      if (scenario === "success during editing") {
        await expect(page.getByRole("button", { name: "Add custom connector" })).toBeDisabled();
        confirmation.resolve();
        await expect(page.getByText("Confirming connections…")).toBeVisible();
        await page.getByRole("button", { name: "Add custom connector" }).click();
        await page.getByLabel("Slug").fill("current-draft");
      }
    } finally {
      confirmation.resolve();
      installationsRead.resolve();
    }
    if (scenario === "success during editing") {
      await expect(page.locator(".connector-item")).toContainText("Saved local account");
      await expect(page.getByLabel("Slug")).toHaveValue("current-draft");
      await page.getByRole("dialog").getByRole("button", { name: "Close", exact: true }).click();
    }
    await expect(page.getByRole("dialog")).toBeHidden();
    if (status === "success") await expect(page.getByText("Saved local account")).toBeVisible();
    else await expect(page.locator(".connector-item")).toHaveCount(0);
  });
}
