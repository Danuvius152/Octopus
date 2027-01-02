import { useLayoutEffect, useRef, useState } from "react";
import { downloadBlob } from "../lib/downloadBlob";
import { imageUrl, mediaType, releaseImage } from "../lib/fileMedia";
import { FileTransferError, readPrivateFile, type FileTarget } from "../lib/privateFile";
import { useSessionStore } from "../stores/sessionStore";

type Action = "image" | "pdf" | "preview" | "download";

// The creating page owns delivered URLs independently of the dialog.
function watchPreview(tab: Window, src: string, hasLeft: () => boolean) {
  const { accountGeneration } = useSessionStore.getState();
  let released = false;
  const unsubscribe = useSessionStore.subscribe(state => {
    if (state.accountGeneration !== accountGeneration) release();
  });
  const timer = window.setInterval(() => {
    if (tab.closed || hasLeft()) release();
  }, 1000);
  window.addEventListener("pagehide", release);

  function release() {
    if (released) return;
    released = true;
    window.clearInterval(timer);
    window.removeEventListener("pagehide", release);
    unsubscribe();
    URL.revokeObjectURL(src);
  }
}

function display(tab: Window, src: string, filename: string, pdf: boolean, fragment = "") {
  try {
    if (pdf) {
      const blank = tab.document;
      tab.location.replace(src + fragment);
      watchPreview(tab, src, () => {
        try {
          const url = tab.location.href.split("#", 1)[0];
          if (url === "about:blank") return tab.document !== blank;
          return url !== src;
        } catch {
          // Native viewers may hide the location. Keep watching for close or sign-out.
          return false;
        }
      });
    } else {
      // Browsers restrict top-level data: navigation. An img also keeps SVG
      // in image mode when the user opens the original attachment.
      function render(doc: Document) {
        const image = doc.createElement("img");
        image.alt = filename;
        image.src = src + fragment;
        doc.title = filename;
        doc.body.replaceChildren(image);
      }
      let current = tab.document;
      render(current);
      if (!src.startsWith("blob:")) return;
      // Reload clears about:blank's DOM. Only restore this particular preview.
      const marker = "about:blank#preview-" + crypto.getRandomValues(new Uint32Array(4)).join("-");
      tab.location.replace(marker);
      watchPreview(tab, src, () => {
        let doc: Document;
        let href: string;
        try {
          doc = tab.document;
          href = tab.location.href;
        } catch (error) {
          // The image preview always has a same-origin document.
          return error instanceof DOMException && error.name === "SecurityError";
        }
        if (href !== marker) return true;
        if (doc === current) return false;
        if (!doc.body) return false;
        render(doc);
        current = doc;
        return false;
      });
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
      } else {
        file.check();
        if (tab && !ownsBlankTab()) return;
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
