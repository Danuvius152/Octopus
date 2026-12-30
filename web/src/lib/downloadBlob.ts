export const BLOB_REVOKE_DELAY_MS = 60_000;

/** Trigger a client-side download and keep the Blob URL alive long enough for
 * browsers such as Safari and Firefox to finish reading it. */
export function downloadBlob(blob: Blob, filename: string): void {
  // Downloads, including files still held in a local draft, never need a
  // document-capable media type on a same-origin object URL.
  const url = URL.createObjectURL(blob.slice(0, blob.size, "application/octet-stream"));
  window.setTimeout(() => URL.revokeObjectURL(url), BLOB_REVOKE_DELAY_MS);
  downloadUrl(url, filename);
}

export function downloadUrl(url: string, filename: string): void {
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
}
