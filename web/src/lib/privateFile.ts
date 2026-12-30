import { useSessionStore } from "../stores/sessionStore";
import { accountFetch } from "./accountFetch";
import { MAX_ATTACHMENT_BYTES } from "./chatSnapshot";

export class FileTransferError extends Error {}

const attachmentRoute = /^\/api\/sessions\/[^/]+\/attachments\/[^/]+$/;
const viewerRoute = /^\/api\/sessions\/[^/]+\/files$/;

export type FileTarget = { url: string; attachment?: boolean; fragment?: string };

// Markdown also carries arbitrary website URLs. Only the two session byte
// routes on this origin are eligible to receive an account header.
export function sessionFileTarget(src?: string): FileTarget | undefined {
  if (!src) return;
  let parsed: URL;
  try {
    parsed = new URL(src, window.location.href);
  } catch {
    return;
  }
  if (parsed.origin !== location.origin || parsed.username || parsed.password) return;
  // Resolve the router's trailing-slash redirect locally. Authenticated
  // byte reads reject network redirects.
  parsed.pathname = parsed.pathname.replace(/(?:\/|%2f)+$/i, "");
  // ASGI routes after one percent decode. Only ASCII (including slashes)
  // affects these patterns. Keep the original encoded identifiers on the wire.
  const path = parsed.pathname.replace(/%([0-7][\da-f])/gi, (_, hex: string) =>
    String.fromCharCode(parseInt(hex, 16)));
  const attachment = attachmentRoute.test(path);
  if (!attachment && !viewerRoute.test(path)) return;
  parsed.searchParams.delete("token");
  const fragment = parsed.hash;
  parsed.hash = "";
  return { url: parsed.href, fragment, attachment };
}

// Session byte routes use Starlette FileResponse's quoted or UTF-8 form.
function responseName(response: Response) {
  const disposition = response.headers.get("content-disposition") ?? "";
  const encoded = /; filename\*=utf-8''([^;]+)$/i.exec(disposition);
  if (encoded) return decodeURIComponent(encoded[1]);
  return /; filename="([^"]+)"$/i.exec(disposition)?.[1];
}

async function attachmentBytes(response: Response, signal: AbortSignal) {
  const reader = response.body?.getReader();
  if (!reader) throw new FileTransferError("Attachment unavailable.");
  const chunks: BlobPart[] = [];
  let size = 0;
  try {
    if (Number(response.headers.get("content-length")) > MAX_ATTACHMENT_BYTES) {
      throw new FileTransferError("Attachment exceeds 25 MiB.");
    }
    while (true) {
      signal.throwIfAborted();
      const { value, done } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > MAX_ATTACHMENT_BYTES) throw new FileTransferError("Attachment exceeds 25 MiB.");
      chunks.push(value);
    }
    return new Blob(chunks, { type: response.headers.get("content-type") ?? "" });
  } finally {
    void reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

export async function readPrivateFile({ url, attachment }: FileTarget, token: string, signal: AbortSignal) {
  const generation = useSessionStore.getState().accountGeneration;
  const response = await accountFetch(url, {
    headers: { Authorization: `Bearer ${token}` }, cache: "no-store", redirect: "error", signal,
  });
  signal.throwIfAborted();
  if (!response.ok) throw new FileTransferError(`Couldn't read the file (HTTP ${response.status}).`);
  const blob = attachment ? await attachmentBytes(response, signal) : await response.blob();
  // Streaming bypasses accountFetch's body helpers.
  const check = () => {
    signal.throwIfAborted();
    if (useSessionStore.getState().accountGeneration !== generation) throw new DOMException("Sign-in changed", "AbortError");
  };
  check();
  const inline = /^inline(?:;|$)/i.test(response.headers.get("content-disposition") ?? "");
  return { blob, responseUrl: response.url, filename: responseName(response), inline, check };
}
