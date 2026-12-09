import type { FileViewerMetadata } from "../src/api";
import { mockChatGet, mockChatTest } from "./mock-chat";
import { expectPdf, pdfFixtureBytes as document, pdfFixtureName as filename, pdfWithRotation } from "./pdf-fixtures";
import { expect, type Page } from "./test";

mockChatTest.use({ channel: "chromium" });

async function openPdfRenderer(page: Page, bytes: Buffer) {
  const session = "pdf-renderer";
  const files = `/api/sessions/${session}/files`;
  const meta: FileViewerMetadata = {
    source: "workspace", path: filename, absolute_path: `/fixture/${filename}`,
    canonical_path_id: "pdf-file", canonical_directory: { path: "/fixture", path_id: "pdf-directory" },
    kind: "pdf", mime_type: "application/pdf", size: bytes.length,
  };
  const metadataQuery = new URLSearchParams({ path: filename });
  const contentQuery = new URLSearchParams({
    path: filename, viewer: "1", source: meta.source, canonical_path_id: meta.canonical_path_id, preview: "true",
  });
  await mockChatGet(page, `${files}/meta?${metadataQuery}`, (route) => route.fulfill({ json: meta }));
  await mockChatGet(page, `${files}?${contentQuery}`, (route) => route.fulfill({ body: bytes, contentType: meta.mime_type }));
  await page.goto(`/e2e/fixtures/pdf-viewer.html?${new URLSearchParams({ session, path: filename })}`);
  return page.getByRole("dialog");
}

mockChatTest("PDF rendering remains available if the browser cannot start its worker", async ({ page }) => {
  await page.addInitScript(() => {
    const NativeWorker = window.Worker;
    window.Worker = class extends NativeWorker {
      constructor(url: string | URL, options?: WorkerOptions) {
        if (String(url).includes("pdf.worker")) {
          window.document.documentElement.dataset.pdfWorkerBlocked = "true";
          throw new DOMException("PDF worker unavailable", "SecurityError");
        }
        super(url, options);
      }
    };
  });
  await expectPdf(await openPdfRenderer(page, document));
  await expect(page.locator("html")).toHaveAttribute("data-pdf-worker-blocked", "true");
});

mockChatTest("dragging over rotated PDF text selects the drawn words", async ({ page }) => {
  const label = "Rotated PDF text";
  const pdf = await expectPdf(await openPdfRenderer(page, pdfWithRotation([label], 90)), label);
  expect(page.workers().some((worker) => worker.url().includes("pdf.worker"))).toBe(true);
  const canvas = pdf.locator("canvas");
  const bounds = (await canvas.boundingBox())!;
  const ink = await canvas.evaluate((node: HTMLCanvasElement) => {
    const { width, height } = node;
    const { data } = node.getContext("2d")!.getImageData(0, 0, width, height);
    let left = width;
    let right = 0;
    let top = height;
    let bottom = 0;
    for (let y = 0; y < height; y++) {
      for (let x = 0; x < width; x++) {
        if (data[(y * width + x) * 4] < 128) {
          left = Math.min(left, x);
          right = Math.max(right, x);
          top = Math.min(top, y);
          bottom = Math.max(bottom, y);
        }
      }
    }
    return { x: (left + right) / (2 * width), top: top / height, bottom: bottom / height };
  });
  expect(ink.bottom).toBeGreaterThan(ink.top);
  const x = bounds.x + ink.x * bounds.width;
  await page.mouse.move(x, bounds.y + ink.top * bounds.height - 2);
  await page.mouse.down();
  await page.mouse.move(x, bounds.y + (ink.top + 0.9 * (ink.bottom - ink.top)) * bounds.height, { steps: 14 });
  await page.mouse.up();
  await expect.poll(() => canvas.evaluate((node) => node.ownerDocument.getSelection()?.toString())).toMatch(/^Rotated PDF/);
});
