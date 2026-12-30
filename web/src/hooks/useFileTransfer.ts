import { useLayoutEffect, useRef, useState } from "react";
import { downloadBlob, downloadUrl } from "../lib/downloadBlob";
import { dataUrl, imageUrl, mediaType, needsIsolation, releaseImage } from "../lib/fileMedia";
import { FileTransferError, readPrivateFile, type FileTarget } from "../lib/privateFile";

type Action = "image" | "pdf" | "preview" | "download";

// Once handed off, the new tab can reload and print independently of the
// dialog. The creating page owns the URL until the tab closes or it unloads.
function display(tab: Window, src: string, filename: string, pdf: boolean, fragment = "") {
  try {
    if (pdf) {
      tab.location.replace(src + fragment);
    } else {
      // Browsers restrict top-level data: navigation. An img also keeps SVG
      // in image mode when the user opens the original attachment.
      const image = tab.document.createElement("img");
      image.alt = filename;
      image.src = src + fragment;
      tab.document.title = filename;
      tab.document.body.replaceChildren(image);
    }
    if (src.startsWith("blob:")) {
      const timer = window.setInterval(() => {
        if (!tab.closed) return;
        window.clearInterval(timer);
        URL.revokeObjectURL(src);
      }, 1000);
    }
  } catch (error) {
    releaseImage(src);
    throw error;
  }
}

export function useFileTransfer(target: FileTarget | null | undefined, token: string, filename: string) {
  const { url, attachment, fragment } = target ?? {};
  const pending = useRef<AbortController | null>(null);
  const [error, setError] = useState("");
  useLayoutEffect(() => {
    setError("");
    return () => pending.current?.abort();
  }, [url, attachment, fragment, token, filename]);

  async function run(action: Action) {
    if (!url) return;
    pending.current?.abort();
    const controller = new AbortController();
    pending.current = controller;
    const { signal } = controller;
    setError("");
    const preview = action === "pdf" || action === "preview";
    const nativePdf = preview && navigator.pdfViewerEnabled !== false;
    const endpoint = new URL(url);
    if (action === "pdf") endpoint.searchParams.set("preview", "true");
    const request = endpoint.href;
    let tab: Window | null = null;
    let timer: number | undefined;
    let initial: Document | undefined;
    const ownsBlankTab = () => {
      try {
        return tab && !tab.closed && tab.document === initial;
      } catch {
        return false; // The user navigated away during the read.
      }
    };
    const cancel = () => {
      window.clearInterval(timer);
      if (ownsBlankTab()) tab?.close();
      tab = null;
    };
    try {
      const wantsTab = action === "image" || nativePdf;
      if (wantsTab) tab = window.open("", "_blank");
      // Markdown preview requests may resolve to a download without a tab.
      const blocked = "Allow pop-ups to open the file.";
      if (wantsTab && !tab && action !== "preview") throw new FileTransferError(blocked);
      if (tab) {
        tab.opener = null;
        initial = tab.document;
        timer = window.setInterval(() => {
          if (!ownsBlankTab()) controller.abort();
        }, 500);
        signal.addEventListener("abort", cancel, { once: true });
        initial.title = filename;
      }
      const file = await readPrivateFile({ url: request, attachment }, token, signal);
      const { blob, responseUrl } = file;
      const name = file.filename ?? filename;
      // An authored link can name an alias. Only the server knows whether
      // the canonical target qualifies for inline PDF preview.
      const pdf = preview && file.inline && mediaType(blob) === "application/pdf";
      if (action === "pdf" && !pdf) {
        throw new FileTransferError("The original PDF is no longer available.");
      }
      if (action === "image" || (nativePdf && pdf)) {
        if (!tab) throw new FileTransferError(blocked);
        const src = pdf ? URL.createObjectURL(blob) : await imageUrl(blob, signal, request, responseUrl, filename, file.filename);
        try {
          file.check();
          if (!ownsBlankTab()) throw new Error("Tab closed");
        } catch (cause) {
          releaseImage(src);
          throw cause;
        }
        display(tab, src, name, pdf, fragment);
        tab = null;
      } else if (needsIsolation(blob, request, responseUrl, filename, file.filename)) {
        const src = await dataUrl(blob, signal);
        file.check();
        downloadUrl(src, name);
      } else {
        file.check();
        downloadBlob(blob, name);
      }
    } catch (cause) {
      if (!signal.aborted) setError(cause instanceof FileTransferError ? cause.message : "Couldn't open the file. Try again.");
    } finally {
      signal.removeEventListener("abort", cancel);
      cancel();
      if (pending.current === controller) pending.current = null;
    }
  }
  return { run, error };
}
