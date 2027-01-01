import { mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import path from "node:path";
import { gzipSync } from "node:zlib";
import { accountToken, openAsCurrentAccount } from "./current-account";
import { systemAgentId } from "./system-agent";
import { expect, test } from "./test";

const api = "http://localhost:8765/api";
const downloads = test.extend<{ directory: string }>({
  directory: async ({ request, account }, provideDirectory) => {
    if (!account) throw new Error("Downloads require an offline account");
    const workspace = await request.get(`${api}/auth/workspace`, { headers: { Authorization: `Bearer ${accountToken()}` } });
    expect(workspace.ok()).toBeTruthy();
    const directory = mkdtempSync(path.join((await workspace.json()).workspace, "downloads-"));
    try {
      await provideDirectory(directory);
    } finally {
      rmSync(directory, { recursive: true, force: true });
    }
  },
});

downloads("private downloads preserve original bytes and names under a binary media type", async ({ page, request, directory }) => {
  const headers = { Authorization: `Bearer ${accountToken()}` };
  const name = path.basename(directory);
  const created = await request.post(`${api}/sessions`, { headers, data: {
    agent_id: await systemAgentId(request, `${api}/sessions`, headers), name, working_dir: directory,
  } });
  expect(created.ok()).toBeTruthy();
  const source = (await created.json()).id;
  const svg = (padding: number) => Buffer.from(`<svg xmlns="http://www.w3.org/2000/svg">${" ".repeat(padding)}</svg>`);
  const files = [
    { name: "小 图.svg", mimeType: "image/svg+xml", buffer: svg(0) },
    { name: "large.svg", mimeType: "image/svg+xml", buffer: svg(3 * 1024 * 1024) },
    { name: "packed.svgz", mimeType: "image/svg+xml", buffer: gzipSync(svg(100)) },
    { name: "report.xml", mimeType: "application/xml", buffer: Buffer.from("\uFEFF<data>正文</data>\r\n") },
    { name: "raw.bin", mimeType: "application/octet-stream", buffer: Buffer.from([0, 255, 128]) },
  ];
  const alias = { name: "original.svg", buffer: svg(17) };
  writeFileSync(path.join(directory, alias.name), alias.buffer);
  symlinkSync(alias.name, path.join(directory, "alias.png"));
  const linked = await request.post(`${api}/sessions/import`, { headers, data: {
    name: "Alias link", working_dir: directory, messages: [{ role: "assistant", type: "text",
      content: `[Save alias](/api/sessions/${source}/files?path=alias.png)` }],
  } });
  expect(linked.status()).toBe(201);
  await openAsCurrentAccount(page);
  await page.locator(".agent-item", { hasText: "Octo" }).click();
  await page.locator(".session-item .session-name", { hasText: name }).click();
  await page.getByTestId("attachment-file-input").setInputFiles(files);
  await expect(page.locator(".attachment-pending")).toHaveCount(files.length);
  await expect(page.locator(".attachment-pending", { hasText: "uploading" })).toHaveCount(0);
  await page.locator(".chat-input-bar textarea").fill("Originals");
  await page.getByRole("button", { name: "Send message" }).click();
  const attachments = page.locator(".msg-user .msg-attachments");
  for (const file of [...files, alias]) {
    if (file === alias) await page.locator(".session-item .session-name", { hasText: "Alias link" }).click();
    const button = file === alias ? page.getByRole("button", { name: "Save alias" })
      : file.name.endsWith(".svg") || file.name.endsWith(".svgz")
        ? attachments.getByRole("button", { name: `Download ${file.name}`, exact: true })
        : attachments.getByRole("button", { name: file.name });
    const pending = page.waitForEvent("download");
    await button.click();
    const download = await pending;
    expect(download.suggestedFilename()).toBe(file.name);
    expect(readFileSync((await download.path())!).equals(file.buffer)).toBe(true);
    expect(new URL(download.url()).protocol).toBe("blob:");
    expect(await page.evaluate(async url => (await fetch(url)).headers.get("content-type"), download.url()))
      .toBe("application/octet-stream");
  }
});
