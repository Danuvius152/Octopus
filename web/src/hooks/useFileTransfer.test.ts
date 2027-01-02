import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useFileTransfer } from "./useFileTransfer";
import { useSessionStore } from "../stores/sessionStore";

const PNG_BYTES = new Uint8Array([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]);
const PDF_BYTES = new TextEncoder().encode("%PDF-1.4\n%%EOF");

function makeFakeTab() {
  const initialDoc = document.implementation.createHTMLDocument("initial");
  let doc: Document = initialDoc;
  let href = "about:blank";
  let closed = false;
  let docError: unknown = null;
  let hrefError: unknown = null;
  const tab = {
    opener: window as Window | null,
    get closed() { return closed; },
    set closed(value: boolean) { closed = value; },
    get document() {
      if (docError) throw docError;
      return doc;
    },
    location: {
      get href() {
        if (hrefError) throw hrefError;
        return href;
      },
      replace(next: string) { href = next; },
    },
    close() { closed = true; },
  };
  return {
    tab: tab as unknown as Window,
    getHref: () => href,
    setHref: (next: string) => { href = next; },
    setDoc: (next: Document) => { doc = next; },
    setClosed: (value: boolean) => { closed = value; },
    setDocError: (err: unknown) => { docError = err; },
    setHrefError: (err: unknown) => { hrefError = err; },
  };
}

function makeNullBodyDoc() {
  const doc = document.implementation.createHTMLDocument("reloaded");
  let ready = false;
  const realBody = doc.body;
  Object.defineProperty(doc, "body", {
    configurable: true,
    get: () => (ready ? realBody : null),
  });
  return {
    doc,
    realBody,
    makeReady: () => { ready = true; },
  };
}

beforeEach(() => {
  vi.useFakeTimers();
  useSessionStore.getState().setToken("preview-token");
  vi.stubGlobal("URL", Object.assign(URL, {
    createObjectURL: vi.fn(() => "blob:http://localhost/preview-1"),
    revokeObjectURL: vi.fn(),
  }));
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  useSessionStore.getState().setToken("");
});

it("waits quietly through two null-body polls and renders the image once body is ready", async () => {
  const fake = makeFakeTab();
  vi.stubGlobal("open", vi.fn(() => fake.tab));
  vi.stubGlobal("fetch", vi.fn(async () => new Response(PNG_BYTES, {
    status: 200,
    headers: { "Content-Type": "image/png" },
  })));
  const { result } = renderHook(() => useFileTransfer(
    { url: "http://localhost/api/files/pic.png" }, "preview-token", "pic.png",
  ));
  await act(async () => { await result.current.run("image"); });
  const reloaded = makeNullBodyDoc();
  fake.setDoc(reloaded.doc);

  // Two polls while doc.body is null must neither throw nor revoke.
  await act(async () => { vi.advanceTimersByTime(1000); });
  await act(async () => { vi.advanceTimersByTime(1000); });
  expect(URL.revokeObjectURL).not.toHaveBeenCalled();

  reloaded.makeReady();
  const replaceSpy = vi.spyOn(reloaded.realBody, "replaceChildren");
  await act(async () => { vi.advanceTimersByTime(1000); });
  expect(replaceSpy).toHaveBeenCalledTimes(1);
  // Subsequent poll sees doc === current and does not render again.
  await act(async () => { vi.advanceTimersByTime(1000); });
  expect(replaceSpy).toHaveBeenCalledTimes(1);
  expect(URL.revokeObjectURL).not.toHaveBeenCalled();
});

it.each(["marker", "close", "account"] as const)(
  "stops polling and revokes once on %s during null-body wait without writing to new page",
  async (reason) => {
    const fake = makeFakeTab();
    vi.stubGlobal("open", vi.fn(() => fake.tab));
    vi.stubGlobal("fetch", vi.fn(async () => new Response(PNG_BYTES, {
      status: 200,
      headers: { "Content-Type": "image/png" },
    })));
    const { result } = renderHook(() => useFileTransfer(
      { url: "http://localhost/api/files/pic.png" }, "preview-token", "pic.png",
    ));
    await act(async () => { await result.current.run("image"); });
    const reloaded = makeNullBodyDoc();
    fake.setDoc(reloaded.doc);
    const replaceSpy = vi.spyOn(reloaded.realBody, "replaceChildren");

    await act(async () => { vi.advanceTimersByTime(1000); });
    if (reason === "marker") fake.setHref("about:blank#other");
    else if (reason === "close") fake.setClosed(true);
    else act(() => { useSessionStore.getState().setToken("other-token"); });

    reloaded.makeReady();
    await act(async () => { vi.advanceTimersByTime(2000); });
    window.dispatchEvent(new Event("pagehide"));
    expect(replaceSpy).not.toHaveBeenCalled();
    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(1);
  },
);

it.each(["location", "document"] as const)(
  "treats cross-origin SecurityError on %s read as leaving image preview and revokes once",
  async (target) => {
    const fake = makeFakeTab();
    vi.stubGlobal("open", vi.fn(() => fake.tab));
    vi.stubGlobal("fetch", vi.fn(async () => new Response(PNG_BYTES, {
      status: 200,
      headers: { "Content-Type": "image/png" },
    })));
    const { result } = renderHook(() => useFileTransfer(
      { url: "http://localhost/api/files/pic.png" }, "preview-token", "pic.png",
    ));
    await act(async () => { await result.current.run("image"); });
    const err = new DOMException("Blocked a frame with origin", "SecurityError");
    if (target === "location") fake.setHrefError(err);
    else fake.setDocError(err);

    await act(async () => { vi.advanceTimersByTime(1000); });
    await act(async () => { vi.advanceTimersByTime(1000); });
    expect(URL.revokeObjectURL).toHaveBeenCalledTimes(1);
  },
);

it("keeps native PDF preview alive when location is unreadable until tab closes", async () => {
  Object.defineProperty(navigator, "pdfViewerEnabled", { configurable: true, value: true });
  const fake = makeFakeTab();
  vi.stubGlobal("open", vi.fn(() => fake.tab));
  vi.stubGlobal("fetch", vi.fn(async () => new Response(PDF_BYTES, {
    status: 200,
    headers: { "Content-Type": "application/pdf", "Content-Disposition": "inline" },
  })));
  const { result } = renderHook(() => useFileTransfer(
    { url: "http://localhost/api/files/doc.pdf" }, "preview-token", "doc.pdf",
  ));
  await act(async () => { await result.current.run("pdf"); });
  fake.setHrefError(new DOMException("opaque viewer", "SecurityError"));

  await act(async () => { vi.advanceTimersByTime(3000); });
  expect(URL.revokeObjectURL).not.toHaveBeenCalled();

  fake.setClosed(true);
  await act(async () => { vi.advanceTimersByTime(1000); });
  expect(URL.revokeObjectURL).toHaveBeenCalledTimes(1);
});
