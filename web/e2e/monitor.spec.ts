import { enterAccountCredentials } from "./current-account";
import { expect, test } from "./test";

test("Monitor reads instance health, expands diagnostics and changes history windows", async ({ page }) => {
  await page.goto("/");
  await enterAccountCredentials(page);
  await expect(page.locator(".agent-list-header h2")).toHaveText("Agents");
  const reports: URL[] = [];
  page.on("request", request => {
    const url = new URL(request.url());
    if (url.pathname.startsWith("/api/monitor/")) reports.push(url);
  });
  await page.locator("button.btn-manage-monitor").click();
  await expect(page.getByText("Accepting requests")).toBeVisible();
  const monitor = page.locator(".monitor-page");
  await expect(monitor.getByText(/last 24h/)).toBeVisible();
  for (const label of ["Active requests", "Waiting messages", "Paused sessions with backlog",
    "Service PSS", "Combined engine PSS", "Sample wait timeouts"]) {
    await expect(monitor.getByText(label, { exact: true })).toBeVisible();
  }
  await expect(monitor.getByText(/Recent Codex turns|event samples|throughput|TPS/i)).toHaveCount(0);
  expect(reports[0].search).toBe("?window=24h");
  await monitor.getByRole("button", { name: "Process and storage details" }).click();
  await expect(monitor.getByText("MCP sidecars")).toBeVisible();
  const refetched = page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.pathname === "/api/monitor/health" && url.searchParams.get("window") === "7d";
  });
  await monitor.getByRole("button", { name: "7d", exact: true }).click();
  const result = await refetched;
  expect(result.ok()).toBe(true);
  expect(result.headers()["cache-control"]).toBe("no-store");
  await expect(monitor.getByText(/last 7d/)).toBeVisible();
  expect(reports.every(url => url.pathname === "/api/monitor/health")).toBe(true);
});
