import { readFileSync } from "node:fs";
import type { Locator } from "@playwright/test";
import { expect } from "./test";

export const pdfFixtureBytes = readFileSync(new URL("../../tests/fixtures/viewer.pdf", import.meta.url));
export const pdfFixtureName = "指南 %.pdf";

export function pdfWithPages(...labels: string[]) {
  return pdfWithRotation(labels, 0);
}

export function pdfWithRotation(labels: string[], rotation: number) {
  const objects = [
    "<< /Type /Catalog /Pages 2 0 R >>",
    `<< /Type /Pages /Count ${labels.length} /Kids [${labels.map((_, index) => `${4 + index * 2} 0 R`).join(" ")}] >>`,
    "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
  ];
  for (const [index, label] of labels.entries()) {
    const stream = label ? `BT /F1 22 Tf 45 180 Td (${label}) Tj ET\n` : "";
    objects.push(`<< /Type /Page /Parent 2 0 R /MediaBox [0 0 320 240] /Rotate ${rotation} /Resources << /Font << /F1 3 0 R >> >> /Contents ${5 + index * 2} 0 R >>`);
    objects.push(`<< /Length ${Buffer.byteLength(stream)} >>\nstream\n${stream}endstream`);
  }
  return pdfFromObjects(objects);
}

function pdfFromObjects(objects: string[]) {
  let pdf = "%PDF-1.4\n";
  const offsets: string[] = [];
  for (const [index, object] of objects.entries()) {
    offsets.push(`${String(Buffer.byteLength(pdf)).padStart(10, "0")} 00000 n \n`);
    pdf += `${index + 1} 0 obj\n${object}\nendobj\n`;
  }
  return Buffer.from(`${pdf}xref\n0 ${objects.length + 1}\n0000000000 65535 f \n${offsets.join("")}` +
    `trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${Buffer.byteLength(pdf)}\n%%EOF\n`);
}

const drawScan = "q 320 0 0 240 0 0 cm /Scan Do Q\n";

function scanImage(damaged = false) {
  const image = damaged ? "/Filter /DCTDecode /Length 12 >>\nstream\ninvalid JPEG"
    : "/Filter /ASCIIHexDecode /Length 7 >>\nstream\n00FF00>";
  const dimensions = damaged ? "/Width 300 /Height 300" : "/Width 1 /Height 1";
  return `<< /Type /XObject /Subtype /Image /ColorSpace /DeviceRGB /BitsPerComponent 8 ${dimensions} ${image}\nendstream`;
}

export function pdfWithScan({ damaged = false } = {}) {
  const content = drawScan + "0 0 1 rg 24 24 32 32 re f\nBT /F1 22 Tf 45 180 Td (Visible page text) Tj ET\n";
  return pdfFromObjects([
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 320 240] /Resources << /XObject << /Scan 5 0 R >> /Font << /F1 6 0 R >> >> /Contents 4 0 R >>",
    `<< /Length ${content.length} >>\nstream\n${content}endstream`,
    scanImage(damaged),
    "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
  ]);
}

export function pdfWithStamp() {
  return pdfFromObjects([
    "<< /Type /Catalog /Pages 2 0 R >>",
    "<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 320 240] /Resources << >> /Annots [4 0 R] >>",
    "<< /Type /Annot /Subtype /Stamp /Rect [0 0 320 240] /F 4 /AP << /N 5 0 R >> >>",
    `<< /Type /XObject /Subtype /Form /BBox [0 0 320 240] /Resources << /XObject << /Scan 6 0 R >> >> /Length ${drawScan.length} >>\nstream\n${drawScan}endstream`,
    scanImage(),
  ]);
}

export async function expectPdf(dialog: Locator, text = "PDF preview ready") {
  const reader = dialog.getByTitle("PDF preview").contentFrame();
  await expect(reader.getByText(text, { exact: true })).toBeVisible();
  await expect(reader.locator("canvas")).toBeVisible();
  return reader;
}
