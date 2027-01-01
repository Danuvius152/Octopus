import { copyFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { cleanupAccount, createTestAccount } from "./account-resources";
import { enterAccountCredentials, type TestAccount } from "./current-account";
import { expectPdf, pdfFixtureBytes } from "./pdf-fixtures";
import { expect, test, type APIRequestContext, type Page } from "./test";

const api = "http://localhost:8765/api";
const previews = test.extend<{ second: TestAccount }>({
  second: async ({ request }, provide) => {
    const account = await createTestAccount(request, process.env.OCTOPUS_E2E_ACCOUNT_TOKEN!);
    try {
      await provide(account);
    } finally {
      await cleanupAccount(request, account);
    }
  },
});
previews.use({ channel: "chromium" });

async function prepare(request: APIRequestContext, account: TestAccount) {
  const headers = { Authorization: `Bearer ${account.token}` };
  const workspace = await request.get(`${api}/auth/workspace`, { headers });
  expect(workspace.ok()).toBeTruthy();
  const directory = (await workspace.json()).workspace;
  copyFileSync(new URL("../public/icon-192.png", import.meta.url), path.join(directory, "image.png"));
  writeFileSync(path.join(directory, "report.pdf"), pdfFixtureBytes);
  const source = await request.post(`${api}/sessions/import`, { headers, data: { name: "Source", working_dir: directory } });
  expect(source.status()).toBe(201);
  const image = `/api/sessions/${(await source.json()).id}/files?path=image.png`;
  const chat = await request.post(`${api}/sessions/import`, { headers, data: {
    name: account.username, working_dir: directory,
    messages: [{ role: "assistant", type: "text", content: `![Icon](${image})` }],
  } });
  expect(chat.status()).toBe(201);
}

async function openPreviews(page: Page, account: TestAccount) {
  await page.locator(".agent-item", { hasText: "Octo" }).click();
  await page.locator(".session-item").getByText(account.username, { exact: true }).click();
  const imageTab = page.context().waitForEvent("page");
  await page.getByRole("button", { name: "Open original image: Icon" }).click();
  const image = await imageTab;
  await expect(image.locator("img")).toHaveJSProperty("naturalWidth", 192);
  const src = await image.locator("img").evaluate((node: HTMLImageElement) => node.src);
  expect(src).toMatch(/^blob:/);
  await page.bringToFront();
  await page.locator(".chat-input-bar textarea").fill("/showme report.pdf");
  await page.locator("button.btn-send").click();
  const dialog = page.getByRole("dialog");
  await expectPdf(dialog);
  const pdfTab = page.context().waitForEvent("page");
  await dialog.getByRole("button", { name: "Open in new tab" }).click();
  const pdf = await pdfTab;
  await pdf.waitForURL(/^blob:/);
  await page.bringToFront();
  await dialog.getByRole("button", { name: "Close", exact: true }).click();
  const urls = [src, pdf.url()];
  const readable = () => page.evaluate(urls => Promise.all(urls.map(async url => {
    try { return (await (await fetch(url)).blob()).size > 0; } catch { return false; }
  })), urls);
  expect(await readable()).toEqual([true, true]);
  return { image, pdf, readable };
}

for (const remote of [false, true]) {
  for (const change of ["logout", "switch"]) {
    previews(`preview tabs survive ${remote ? "cross-tab" : "local"} ${change} but old addresses expire`, async ({
      page, request, account, second,
    }) => {
      if (!account) throw new Error("Offline account required");
      await prepare(request, account);
      if (change === "switch") await prepare(request, second);
      // Keep the fixture login valid for cleanup after browser logout.
      await page.goto("/");
      await enterAccountCredentials(page);
      const { image, pdf, readable } = await openPreviews(page, account);
      if (!remote && change === "logout") {
        await image.evaluate(() => { document.documentElement.dataset.beforeReload = "yes"; });
        await image.reload();
        expect(await image.evaluate(() => document.documentElement.dataset.beforeReload)).toBeUndefined();
        await expect(image.locator("img")).toHaveJSProperty("naturalWidth", 192);
        // The native PDF print round trip is covered in pdf-preview.spec.ts.
        const print = await image.pdf();
        expect(print.toString("latin1")).toMatch(/\/Subtype\s*\/Image\b/);
        expect(await readable()).toEqual([true, true]);
      }
      await page.evaluate(() => { document.documentElement.dataset.creator = "original"; });
      const actor = remote ? await page.context().newPage() : page;
      if (remote) await actor.goto("/");
      await expect(actor.locator(".account-handle")).toHaveText(account.username);
      if (change === "logout") {
        await actor.locator("button.btn-account").click();
        await actor.locator(".menu-sign-out").click();
        await expect(page.locator("#username")).toBeVisible();
      } else {
        // Commit a different login directly without logging out or reloading the creator.
        expect(await actor.evaluate(async token => {
          const modulePath = "/src/stores/sessionStore.ts";
          return (await import(modulePath)).commitBrowserLogin(token);
        }, second.token)).toBe(true);
        await expect(page.locator(".account-handle")).toHaveText(second.username);
      }
      await expect.poll(readable).toEqual([false, false]);
      // App.signOut reloads its own page. All other cases must revoke in the live creator.
      if (remote || change === "switch") {
        expect(await page.evaluate(() => document.documentElement.dataset.creator)).toBe("original");
      }
      expect(image.isClosed()).toBe(false);
      expect(pdf.isClosed()).toBe(false);
      if (change === "switch") await openPreviews(page, second);
    });
  }
}
