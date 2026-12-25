export const BLOB_REVOKE_DELAY_MS = 60_000;

/** Trigger a client-side download and keep the Blob URL alive long enough for
 * browsers such as Safari and Firefox to finish reading it. */
export function downloadBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  window.setTimeout(() => URL.revokeObjectURL(url), BLOB_REVOKE_DELAY_MS);
}
