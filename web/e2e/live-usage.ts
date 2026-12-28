import type { Locator } from "@playwright/test";
import type { components } from "../src/api/contracts";
import { ACCOUNT_API as API } from "./account-resources";
import { accountToken, enterAccountCredentials, PROVISIONING_ACCOUNT } from "./current-account";
import { expect, test, type APIRequestContext, type Page } from "./test";

type Schema = components["schemas"];
type Row = Schema["UsageRow"];
type Backend = Schema["BackendKind"];
const names = { codex: "Codex", "claude-code": "Claude Code", "antigravity-cli": "AGY" };

async function record(name: string, data: unknown) {
  await test.info().attach(name, { contentType: "application/json", body: JSON.stringify(data) });
}

async function reading(details: Locator, row: Row) {
  const summary = details.locator("summary");
  if (!await details.evaluate(el => el.hasAttribute("open"))) await summary.click();
  const counts = new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 });
  const amount = (n: number | null, suffix = "") => n === null ? "—" : counts.format(n) + suffix;
  const speed = row.speeds[0];
  const money = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumFractionDigits: 6 });
  const fields = {
    "Weighted TPS": amount(speed.weighted, " tok/s"), "Latest TPS": amount(speed.latest, " tok/s"),
    "Cache read": amount(row.cache_pct, "%"), "Total tokens": amount(row.total_tokens),
    "API USD": row.usd === null ? "—" : money.format(Number(row.usd)),
  };
  for (const [label, value] of Object.entries(fields)) {
    const cell = summary.getByText(new RegExp("^" + label + "( · partial)?$")).locator("..");
    await expect.poll(() => cell.evaluate(el => el.childNodes[1]?.textContent)).toBe(value);
  }
  const parts = details.locator(":scope > div");
  for (const [label, value] of Object.entries({
    Input: amount(row.input_tokens), Output: amount(row.output_tokens), Reasoning: amount(row.reasoning_tokens),
    "Cache read": amount(row.cache_read_tokens), "Cache write": amount(row.cache_write_tokens),
    "Latest whole turn": amount(row.turn_ms === null ? null : row.turn_ms / 1000, " s"),
    "Latest first output": amount(row.first_output_ms, " ms"),
  })) {
    const cell = parts.getByText(new RegExp("^" + label + "( · .*)?$")).locator("..");
    await expect.poll(() => cell.evaluate(el => el.childNodes[1]?.textContent)).toBe(value);
  }
  if (speed.weighted === null) await expect(parts).toContainText("No response clock for this unit.");
  for (const reason of row.unpriced_reasons) await expect(parts).toContainText(reason);
  if (row.standard_usd !== null) {
    await expect(summary).toContainText("Includes standard-rate estimates for missing response tiers");
    await expect(parts).toContainText(`total includes ${money.format(Number(row.standard_usd))} estimated at standard rates`);
  }
  return details.innerText();
}

export async function liveUsage(request: APIRequestContext, backend: Backend) {
  const headers = { Authorization: "Bearer " + accountToken() };
  const admin = { Authorization: "Bearer " + process.env.OCTOPUS_E2E_ACCOUNT_TOKEN };
  const health = API + "/monitor/health";
  expect((await request.get(health, { headers })).status()).toBe(403);
  async function results() {
    const response = await request.get(health, { headers: admin });
    expect(response.ok()).toBe(true);
    const data: Schema["MonitorHealth"] = await response.json();
    expect(data.admission).toBe("ready");
    return data.requests.find(r => r.backend === backend);
  }
  const initial = await results();
  async function read() {
    const response = await request.get(API + "/usage/summary?tz=UTC", { headers });
    expect(response.ok()).toBe(true);
    expect(response.headers()["cache-control"]).toBe("no-store");
    const report: Schema["UsageSummary"] = await response.json();
    return report.overview.find(r => r.backend === backend)!;
  }
  let last = await read();
  expect(last.status).toBe("missing");
  await record("initial", { usage: last, success: initial?.success ?? 0 });
  async function afterTurn(n: number) {
    const prior = last.output_tokens ?? 0;
    await expect.poll(async () => {
      last = await read();
      return last.output_tokens ?? 0;
    }, { timeout: 15_000 }).toBeGreaterThan(prior);
    expect(last.collection_issues).toEqual([]);
    expect(last.total_tokens).toBeGreaterThan(0);
    expect(last.speeds).toHaveLength(1);
    if (backend === "codex") {
      expect(last.speeds[0].weighted).toBeGreaterThan(0);
      expect(last.speeds[0].latest_at).toBeGreaterThan(0);
    } else {
      expect(last.speeds[0]).toMatchObject({ weighted: null, latest: null, latest_at: null });
    }
    await record("turn-" + n, last);
  }

  async function verify(page: Page) {
    const expected = (initial?.success ?? 0) + 2;
    await expect.poll(async () => (await results())?.success, { timeout: 15_000 }).toBe(expected);
    const open = page.locator("button.btn-manage-usage");
    const overview = page.getByRole("region", { name: "Overview" });
    const breakdown = page.getByRole("region", { name: "Breakdown" });
    const quotas = page.getByRole("region", { name: "Subscription quotas" });
    async function check(group: Schema["UsageSummary"]["group"], action: Locator, stage: string) {
      const pending = page.waitForResponse(r => new URL(r.url()).pathname === "/api/usage/summary" && r.ok());
      await action.click();
      const report: Schema["UsageSummary"] = await (await pending).json();
      expect(report.group).toBe(group);
      expect(report.overview.find(r => r.backend === backend)).toEqual(last);
      await expect(breakdown.getByRole("heading")).toHaveText("By " + group);
      const row = overview.locator("details").filter({ has: page.getByText(names[backend], { exact: true }) });
      const actual = await reading(row, last);
      expect(report.groups.length).toBeGreaterThan(0);
      if (group === "agent") expect(report.groups.map(g => g.label)).toEqual(["Octo"]);
      expect(report.groups.reduce((sum, g) => sum + (g.total_tokens ?? 0), 0)).toBe(last.total_tokens);
      const rows = breakdown.locator("details");
      await expect(rows).toHaveCount(report.groups.length);
      const displayed = [];
      for (const [i, item] of report.groups.entries()) {
        if (group !== "backend") expect(item.label_status).toBe("named");
        await expect(rows.nth(i).locator("summary")).toContainText(item.label ?? names[backend]);
        displayed.push(await reading(rows.nth(i), item));
      }
      await record(stage, { tz: report.tz, start: report.start_utc, end: report.end_utc,
        overview: last, actual, groups: report.groups, displayed });
    }
    await check("backend", open, "open");
    await expect(page.locator("button.btn-manage-monitor")).toHaveCount(0);
    // AGY can name Claude in a bucket. Only card headings identify sources.
    const sources = quotas.getByRole("article").getByRole("heading");
    const sharedNames = ["Codex · Shared", "AGY · Shared"];
    await expect(sources).toHaveText(sharedNames);
    const source = async () => {
      const response = await request.get(API + "/usage/quotas", { headers });
      expect(response.ok()).toBe(true);
      const snapshot: Schema["QuotaSnapshot"] = await response.json();
      expect(snapshot.sources.map(s => s.backend).sort()).toEqual(["antigravity-cli", "codex"]);
      return snapshot.sources.find(s => s.backend === backend && s.shared);
    };
    if (backend !== "claude-code" && process.env.OCTOPUS_E2E_USAGE_PROVIDER === backend) {
      const card = quotas.getByRole("article").filter({ hasText: names[backend] + " · Shared" });
      await expect(card.getByText(/^Read /)).toBeVisible({ timeout: 18_000 });
      async function checkQuota(stage: string) {
        const sample = await source();
        expect(sample?.status).toBe("measured");
        expect(sample?.windows.length).toBeGreaterThan(0);
        const percent = new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 });
        for (const w of sample!.windows) {
          const label = card.getByText(w.pool + " " + w.window, { exact: true });
          await expect(label).toBeVisible();
          if (w.remaining_pct !== null)
            await expect(label.locator("..").locator("strong")).toHaveText(percent.format(w.remaining_pct) + "%");
        }
        await record(stage, { sample, displayed: await card.innerText() });
        return sample!.sampled_at!;
      }
      const at = await checkQuota("quota");
      const refresh = quotas.getByRole("button", { name: "Refresh quotas" });
      await expect(refresh).toBeEnabled({ timeout: 21_000 });
      const published = page.waitForResponse(async response => {
        if (new URL(response.url()).pathname !== "/api/usage/quotas" || !response.ok()) return false;
        const data: Schema["QuotaSnapshot"] = await response.json();
        return data.sources.some(s => s.backend === backend && (s.sampled_at ?? 0) > at);
      }, { timeout: 18_000 });
      await refresh.click();
      await published;
      expect(await checkQuota("manual")).toBeGreaterThan(at);
    } else await source();
    for (const group of ["model", "agent"] as const) {
      await check(group, page.getByRole("button", { name: new RegExp("^" + group + "$", "i") }), group);
    }
    await check("agent", page.getByRole("button", { name: "Refresh usage" }), "refresh");
    await page.locator("button.btn-manage-schedules").click();
    await expect(overview).toHaveCount(0);
    await check("backend", open, "reopen");
    await page.locator("button.btn-account").click();
    await page.locator(".menu-sign-out").click();
    await enterAccountCredentials(page, PROVISIONING_ACCOUNT);
    await expect(overview).toHaveCount(0);
    const switched = page.waitForResponse(r => new URL(r.url()).pathname === "/api/usage/summary" && r.ok());
    const shared = page.waitForResponse(r => new URL(r.url()).pathname === "/api/usage/quotas" && r.ok());
    await open.click();
    const other: Schema["UsageSummary"] = await (await switched).json();
    const allowed: Schema["QuotaSnapshot"] = await (await shared).json();
    expect(other.groups).toEqual([]);
    expect(other.overview.every(r => r.status === "missing")).toBe(true);
    expect(allowed.sources.map(s => s.shared)).toEqual([true, true]);
    await expect(overview.getByText("No observations")).toHaveCount(3);
    await expect(sources).toHaveText(sharedNames);
    await record("switched", { status: other.overview.map(r => r.status), shared: allowed.sources,
      sources: await sources.allInnerTexts(),
      displayed: await overview.innerText() });
    await page.locator("button.btn-manage-monitor").click();
    await expect(page.getByText("Accepting requests")).toBeVisible();
    const label = backend === "antigravity-cli" ? "Antigravity" : names[backend];
    const row = page.getByRole("row").filter({ has: page.getByRole("cell", { name: label, exact: true }) });
    await expect(page.getByRole("columnheader", { name: "Success P95" })).toBeVisible();
    const final = await results();
    expect(final?.success).toBe(expected);
    expect(final?.timed).toBe((initial?.timed ?? 0) + 2);
    await expect(row.getByRole("cell", { name: final!.timed + " / " + expected, exact: true })).toBeVisible();
    await expect(row.getByRole("cell", { name: /^\d+(\.\d+)?m?s$/ })).toHaveCount(2);
    await expect(row).not.toContainText("tok/s");
    await record("health", { final, displayed: await row.innerText() });
    expect(await read()).toEqual(last);
  }
  return { afterTurn, verify, unchanged: async () => expect(await read()).toEqual(last) };
}
