import { mkdirSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { ACCOUNT_API, cleanupAccount, createTestAccount } from "./account-resources";
import { enterAccountCredentials } from "./current-account";
import { expect, test } from "./test";

test("a member opens personal usage, changes filters, refreshes and reopens", async ({ page }) => {
  await page.goto("/");
  await enterAccountCredentials(page);
  const usage = page.locator(".usage-page");
  const open = page.locator("button.btn-manage-usage");
  const read = (key: string, value: string) => page.waitForResponse(response => {
    const url = new URL(response.url());
    return url.pathname === "/api/usage/summary" && url.searchParams.get(key) === value && response.ok();
  });
  const first = read("window", "7d");
  const local = page.waitForResponse(r => new URL(r.url()).pathname === "/api/usage/quotas");
  let posts = 0;
  page.on("request", request => {
    if (new URL(request.url()).pathname === "/api/usage/quotas/refresh") posts++;
  });
  await open.click();
  expect((await local).headers()["cache-control"]).toBe("no-store");
  const quotas = usage.getByRole("region", { name: "Subscription quotas" });
  await expect(quotas.getByText("Codex · Shared")).toBeVisible();
  await expect(quotas.getByText("AGY · Shared")).toBeVisible();
  await expect(quotas.getByText(/Claude/)).toHaveCount(0);
  const opened = posts;
  expect((await first).headers()["cache-control"]).toBe("no-store");
  await expect(page.locator("button.btn-manage-monitor")).toHaveCount(0);
  const overview = usage.getByRole("region", { name: "Overview" });
  await expect(overview.getByText("No observations")).toHaveCount(3);
  for (const backend of ["Codex", "Claude Code", "AGY"]) {
    await expect(overview.getByText(backend, { exact: true })).toBeVisible();
  }
  for (const [name, key, value] of [["Today", "window", "today"], ["24h", "window", "24h"],
    ["30d", "window", "30d"], ["Model", "group", "model"], ["Agent", "group", "agent"]]) {
    const request = read(key, value);
    await usage.getByRole("button", { name: new RegExp("^" + name + "$", "i") }).click();
    await request;
  }
  const focus = read("backend", "codex");
  await usage.getByLabel("Focus backend").selectOption("codex");
  await focus;
  await usage.getByRole("button", { name: "USD" }).click();
  await expect(usage.getByRole("button", { name: "USD" })).toHaveAttribute("aria-pressed", "true");
  const refreshed = read("group", "agent");
  await usage.getByRole("button", { name: "Refresh usage" }).click();
  await refreshed;
  expect(posts).toBe(opened);
  await page.locator("button.btn-manage-schedules").click();
  await expect(usage).toHaveCount(0);
  const reopened = read("window", "7d");
  await open.click();
  await reopened;
  await expect(overview).toBeVisible();
});

test("narrow usage groups key numbers without horizontal scrolling", async ({ page }) => {
  await page.goto("/");
  await enterAccountCredentials(page);
  // Exercise long, nonempty values without depending on a provider call.
  await page.route("**/api/usage/summary?*", async route => {
    const response = await route.fetch();
    const data = await response.json();
    const [codex] = data.overview;
    Object.assign(codex, {
      status: "partial", total_tokens: 1234567890, cache_pct: 26, usd: "1234.567890000", standard_usd: "0.125000000",
      coverage: [{ unit: "response", observed: 3, totals: 3, timed: 3, cached: 3, priced: 3,
        parts: { input: 3, output: 3, read: 3, reasoning: 1 } }],
      reasoning_tokens: 20,
      speeds: [{ backend: "codex", weighted: 25, latest: 20, latest_at: data.end_utc - 10, latest_ambiguous: false }],
    });
    const bucket = data.buckets.at(-1);
    Object.assign(bucket, {
      partial: true, total_tokens: 1234567890, usd: codex.usd, standard_usd: codex.standard_usd,
      coverage: [...codex.coverage, { unit: "result", observed: 2, totals: 0, timed: null, cached: 0, priced: 0, parts: {} }],
    });
    data.buckets = [bucket];
    data.groups = [{ ...codex, label: "long-model".repeat(12) }];
    await route.fulfill({ response, json: data });
  });
  await page.locator("button.btn-manage-usage").click();
  const overview = page.getByRole("region", { name: "Overview" });
  await expect(overview.getByText("25 tok/s")).toBeVisible();
  await page.setViewportSize({ width: 360, height: 780 });
  await expect(overview.locator("summary").getByText(/standard-rate estimates/)).toBeVisible();
  await overview.getByText("Codex").click();
  await expect(overview.getByText(/total includes \$0\.125 estimated at standard rates/)).toBeVisible();
  await expect(overview.getByText(/Timing 3\/3/)).toBeVisible();
  await expect(overview.getByText("Reasoning · 1/3 responses")).toBeVisible();
  for (const number of ["25 tok/s", "20 tok/s", "26%", "1,234,567,890", "$1,234.56789"]) {
    const metric = overview.locator("summary").getByText(number);
    await expect(metric).toBeVisible();
    const bounds = await metric.boundingBox();
    expect(bounds!.x).toBeGreaterThanOrEqual(0);
    expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(360);
  }
  const trend = page.getByRole("region", { name: "Trend" });
  await trend.getByRole("button", { name: "USD" }).press("Tab");
  const point = trend.getByRole("button", { name: /partial day.*3\/3 responses with totals, 0\/2 results with totals/ });
  await expect(point).toBeFocused();
  await expect(trend.getByText((await point.getAttribute("aria-label"))!, { exact: true })).toBeVisible();
  expect(await page.locator(".usage-page").evaluate(root => [root, ...root.querySelectorAll("section, details, summary")]
    .every(el => el.scrollWidth <= el.clientWidth))).toBe(true);
});

test("a measured private quota disappears on account switch", async ({ page, request, account }) => {
  if (!account || process.env.OCTOPUS_E2E_MODE !== "offline") throw new Error("Requires offline account");
  const credentials = path.join(path.dirname(os.tmpdir()), "credentials");
  expect(process.env.OCTOPUS_CODEX_HOME_DIR).toBe(credentials);
  const created = await request.post(ACCOUNT_API + "/credentials", {
    headers: { Authorization: "Bearer " + account.token },
    data: { backend: "codex", auth_type: "oauth", label: "Team test", secret: "fixture" },
  });
  expect(created.status()).toBe(201);
  const { id } = await created.json();
  expect(id).toMatch(/^[a-f0-9]+$/);
  const home = path.join(credentials, id);
  mkdirSync(home, { recursive: true });
  const claims = { "https://api.openai.com/auth": { chatgpt_user_id: "member", chatgpt_plan_type: "plus" } };
  writeFileSync(path.join(home, "auth.json"), JSON.stringify({ tokens: {
    login_owner_id: "owner", account_id: "team", access_token: "fixture",
    id_token: "x." + Buffer.from(JSON.stringify(claims)).toString("base64url") + ".x",
  } }), { flag: "wx" });
  writeFileSync(path.join(home, "reply"), JSON.stringify({
    account: { userId: "member", account: { type: "chatgpt", planType: "plus" } },
    limits: { accountId: "team", rateLimits: { primary: { usedPercent: 27, windowDurationMins: 300 } } },
  }), { flag: "wx" });

  const other = await createTestAccount(request, process.env.OCTOPUS_E2E_ACCOUNT_TOKEN!);
  try {
    await page.goto("/");
    await enterAccountCredentials(page);
    const open = page.locator("button.btn-manage-usage");
    const cards = page.getByRole("region", { name: "Subscription quotas" });
    await open.click();
    const personal = cards.getByRole("article").filter({ hasText: "Team test" });
    await expect(personal).toContainText("73%", { timeout: 12_000 });
    const a = await request.get(ACCOUNT_API + "/usage/quotas", { headers: { Authorization: "Bearer " + account.token } });
    expect((await a.json()).sources).toContainEqual(expect.objectContaining({
      shared: false, label: "Team test", windows: [expect.objectContaining({ remaining_pct: 73 })],
    }));
    await page.locator("button.btn-account").click();
    await page.locator(".menu-sign-out").click();
    await expect(personal).toHaveCount(0);
    await enterAccountCredentials(page, other);
    await expect(page.locator("button.btn-account")).toContainText(other.username);
    const quotaUrl = new URL("/api/usage/quotas", page.url()).href;
    const [b] = await Promise.all([
      page.waitForResponse(r => r.url() === quotaUrl && r.ok(), { timeout: 5_000 }),
      open.click(),
    ]);
    expect((await b.json()).sources).toEqual([
      expect.objectContaining({ backend: "codex", shared: true }),
      expect.objectContaining({ backend: "antigravity-cli", shared: true }),
    ]);
    await expect(cards.getByRole("article").getByRole("heading")).toHaveText(["Codex · Shared", "AGY · Shared"]);
    await expect(cards).not.toContainText("73%");
  } finally {
    await cleanupAccount(request, other);
  }
});

test("revocation clears usage before another member opens the same page", async ({ page, request, account }) => {
  if (!account) throw new Error("Expected a member account");
  const other = await createTestAccount(request, process.env.OCTOPUS_E2E_ACCOUNT_TOKEN!);
  try {
    await page.goto("/");
    await enterAccountCredentials(page);
    const open = page.locator("button.btn-manage-usage");
    const overview = page.getByRole("region", { name: "Overview" });
    await open.click();
    await expect(overview).toBeVisible();
    const token = await page.evaluate(() => localStorage.getItem("octopus_token"));
    const headers = { Authorization: "Bearer " + token };
    const url = ACCOUNT_API + "/usage/summary?tz=UTC";
    expect((await request.get(url + "&user_id=" + other.user_id, { headers })).status()).toBe(422);
    expect((await request.post(ACCOUNT_API + "/auth/logout", { headers })).ok()).toBe(true);
    expect((await request.get(url, { headers })).status()).toBe(401);
    await page.getByRole("button", { name: "Refresh usage" }).click();
    await expect(page.getByText("Sign in to view usage.")).toBeVisible();
    await expect(overview).toHaveCount(0);
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await enterAccountCredentials(page, other);
    await expect(page.locator("button.btn-account")).toContainText(other.username);
    await expect(overview).toHaveCount(0);
    await open.click();
    await expect(overview.getByText("No observations")).toHaveCount(3);
    await page.locator("button.btn-account").click();
    await page.locator(".menu-sign-out").click();
    await expect(page.locator("#username")).toBeVisible();
  } finally {
    await cleanupAccount(request, other);
  }
});
