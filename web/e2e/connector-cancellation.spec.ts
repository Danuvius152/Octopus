import { enterAccountCredentials } from "./current-account";
import { test, expect } from "./test";
import { deferred } from "../src/test-support/deferred";

for (const scenario of ["cancelled", "success", "success during editing"] as const) {
  test(`OAuth close consumes the authoritative ${scenario} result`, async ({ page, context }) => {
    const status = scenario === "cancelled" ? "cancelled" : "success";
    // OAuth is mocked below; keep other workers' dispatch generations from
    // retiring this operation before the cancellation receipt is exercised.
    await page.routeWebSocket("**/ws*", () => {});
    let installations: Record<string, unknown>[] = [];
    const confirmation = deferred<void>();
    const installationsRead = deferred<void>();
    let holdInstallations = false;
    await context.route("**/oauth-test-authorize", (route) => route.fulfill({ body: "Local OAuth test" }));
    await page.route("**/api/connectors/catalog", (route) => route.fulfill({ json: [{
      kind: "test-provider", display_name: "Local provider", category: "test", allows_multiple: true,
      available: true, scopes: [], custom: false, setup_steps: [],
      authorize_url: "http://localhost:8765/oauth-test-authorize",
    }] }));
    await page.route(/\/api\/connectors$/, async (route) => {
      if (holdInstallations) await installationsRead.promise;
      await route.fulfill({ json: installations });
    });
    await page.route("**/api/connectors/oauth/start", (route) => route.fulfill({ json: {
      login_id: "local-login", authorize_url: "http://localhost:8765/oauth-test-authorize",
    } }));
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
    await page.goto("/");
    await enterAccountCredentials(page);
    await page.locator(".btn-manage-connectors").click();
    await page.locator(".btn-connector-add").click();
    await page.getByRole("button", { name: "Connect", exact: true }).click();
    await expect(page.getByText("Waiting for sign-in in the opened tab…")).toBeVisible();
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
