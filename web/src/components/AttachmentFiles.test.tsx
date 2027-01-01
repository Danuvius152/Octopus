import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useSessionStore } from "../stores/sessionStore";
import { deferred } from "../test-support/deferred";
import { downloadBlob } from "../lib/downloadBlob";
import { MessageBubble } from "./MessageBubble";

const limit = 25 * 1024 * 1024;
const attachment = (filename: string, mime_type: string) => (
  <MessageBubble sessionId="archived" message={{ role: "user", type: "text", content: "See file",
    attachments: [{ id: "file", filename, size: limit, mime_type }] }} />
);

beforeEach(() => {
  useSessionStore.setState({ token: "tok" });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("isolates a mislabeled SVG thumbnail even with no response URL", async () => {
  const fetch = vi.fn(async () => new Response("<svg/>", { headers: { "content-type": "image/png" } }));
  vi.stubGlobal("fetch", fetch);
  const create = vi.spyOn(URL, "createObjectURL");
  render(attachment("图.SvG", "image/png"));
  await waitFor(() => expect(screen.getByAltText("图.SvG")).toHaveAttribute("src", expect.stringMatching(/^data:image\/svg\+xml;/)));
  expect(fetch).toHaveBeenCalledWith(`${location.origin}/api/sessions/archived/attachments/file`,
    expect.objectContaining({ headers: { Authorization: "Bearer tok" }, cache: "no-store" }));
  expect(create).not.toHaveBeenCalled();
});

it("does not expose an executable MIME type while saving a local draft attachment", () => {
  const create = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:local");
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const file = new File(["<svg/>"], "draft.svg", { type: "image/svg+xml" });
  downloadBlob(file, file.name);
  expect(create.mock.calls[0][0]).toMatchObject({ type: "application/octet-stream", size: file.size });
  expect(click.mock.contexts[0]).toMatchObject({ download: file.name });
});

it("downloads an exact-limit attachment by its original name only on request", async () => {
  const fetch = vi.fn(async () => new Response(new Uint8Array(limit)));
  vi.stubGlobal("fetch", fetch);
  const create = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:file");
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  render(attachment("摘要 #1.md", "text/markdown"));
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: /摘要/ }));
  await waitFor(() => expect(click).toHaveBeenCalledOnce());
  expect(click.mock.contexts[0]).toMatchObject({ href: "blob:file", download: "摘要 #1.md" });
  expect(create.mock.calls[0][0]).toMatchObject({ size: limit });
});

it("cancels a growing attachment without a length header at the first excess chunk", async () => {
  const cancel = vi.fn();
  const stream = new ReadableStream({
    start(controller) {
      controller.enqueue(new Uint8Array(limit));
      controller.enqueue(new Uint8Array(1));
    },
    cancel,
  });
  vi.stubGlobal("fetch", async () => new Response(stream));
  const create = vi.spyOn(URL, "createObjectURL");
  render(attachment("report.md", "text/markdown"));
  fireEvent.click(screen.getByRole("button", { name: /report/ }));
  expect(await screen.findByRole("alert")).toHaveTextContent("25 MiB");
  expect(cancel).toHaveBeenCalledOnce();
  expect(create).not.toHaveBeenCalled();
});

it("drops late attachment reads when the message leaves the chat", async () => {
  const response = deferred<Response>();
  const fetch = vi.fn((_url: string, _init: RequestInit) => response.promise);
  vi.stubGlobal("fetch", fetch);
  const create = vi.spyOn(URL, "createObjectURL");
  const view = render(attachment("diagram.png", "image/png"));
  await waitFor(() => expect(fetch).toHaveBeenCalledOnce());
  view.unmount();
  expect(fetch.mock.calls[0][1].signal?.aborted).toBe(true);
  await act(async () => response.resolve(new Response("image", { headers: { "content-type": "image/png" } })));
  expect(create).not.toHaveBeenCalled();
});

it("cancels a download on sign-in change after headers but before the final chunk", async () => {
  const pending = deferred<void>();
  let body!: ReadableStreamDefaultController<Uint8Array>;
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      body = controller;
      body.enqueue(new Uint8Array([1]));
    },
    pull() { pending.resolve(); },
  });
  const read = vi.fn(async (_url: string, _init: RequestInit) => new Response(stream));
  vi.stubGlobal("fetch", read);
  const create = vi.spyOn(URL, "createObjectURL");
  render(attachment("first.txt", "text/plain"));
  fireEvent.click(screen.getByRole("button", { name: /first.txt/ }));
  await pending.promise;
  act(() => useSessionStore.setState(state => ({ token: "next", accountGeneration: state.accountGeneration + 1 })));
  expect(read.mock.calls[0][1].signal?.aborted).toBe(true);
  await act(async () => {
    body.enqueue(new Uint8Array([2]));
    body.close();
  });
  expect(create).not.toHaveBeenCalled();
});

it.each(["switch", "revoke", "cancel"])("withholds a fully read attachment on %s before handoff", async action => {
  const response = new Response("<data/>", { headers: { "content-type": "application/xml" } });
  const reader = response.body!.getReader();
  const release = reader.releaseLock.bind(reader);
  vi.spyOn(response.body!, "getReader").mockReturnValue(reader);
  vi.stubGlobal("fetch", async () => response);
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const view = render(attachment("data.xml", "application/xml"));
  const finished = deferred<void>();
  vi.spyOn(reader, "releaseLock").mockImplementation(() => {
    release();
    // Resume after the read has checked identity, before its caller takes delivery.
    queueMicrotask(finished.resolve);
  });
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: /data.xml/ }));
    await finished.promise;
    if (action === "cancel") view.unmount();
    else useSessionStore.setState(state => ({
      accountGeneration: state.accountGeneration + 1, token: action === "switch" ? "next" : "",
    }));
  });
  expect(click).not.toHaveBeenCalled();
});

it("applies the attachment limit to equivalent encoded routes in Markdown", async () => {
  const fetch = vi.fn(async () => new Response("data", { headers: { "Content-Length": String(limit + 1) } }));
  vi.stubGlobal("fetch", fetch);
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const path = "/%61pi/sessions/archived/%61ttachments%2Fid";
  render(<MessageBubble sessionId="archived" message={{ role: "assistant", type: "text",
    content: `[Report](${path}%2F/?%74oken=old&token=second) [Help](/%61pi/help)` }} />);
  expect(screen.getByRole("link", { name: "Help" })).toHaveAttribute("href", "/%61pi/help");
  fireEvent.click(screen.getByRole("button", { name: "Report" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("25 MiB");
  expect(fetch).toHaveBeenCalledWith(`${location.origin}${path}`, expect.objectContaining({
    headers: { Authorization: "Bearer tok" },
  }));
  expect(click).not.toHaveBeenCalled();
});

it("loads first-party Markdown images and opens the original without reusing a URL token", async () => {
  const fetch = vi.fn(async (_url: string, _init: RequestInit) =>
    new Response("<svg/>", { headers: { "Content-Type": "image/svg+xml" } }));
  vi.stubGlobal("fetch", fetch);
  const tab = { document: document.implementation.createHTMLDocument(), closed: false, close: vi.fn() };
  vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
  const endpoint = "/api/sessions/archived/%66iles?path=x.svg&token=old&source=repo";
  render(<MessageBubble sessionId="archived" message={{ role: "assistant", type: "text", content: [
    `![Chart](${endpoint}#view1)`,
    "Inline ![Logo](/api/%73essions/archived/attachments/id?token=old)",
    `![External](https://example.test${endpoint})`,
  ].join("\n\n") }} />);
  const original = screen.getByRole("button", { name: "Open original image: Chart" });
  expect(original).not.toHaveAttribute("href");
  expect(screen.getByAltText("External")).toHaveAttribute("src", `https://example.test${endpoint}`);
  fireEvent.click(original);
  await waitFor(() => expect(tab.document.querySelector("img")?.src).toMatch(/^data:image\/svg\+xml;.*#view1$/));
  expect(screen.getByAltText("Chart").getAttribute("src")).toBe(tab.document.querySelector("img")?.src);
  for (const name of ["Chart", "Logo"]) {
    expect(screen.getByAltText(name)).toHaveAttribute("src", expect.stringMatching(/^data:image\/svg\+xml;/));
  }
  expect(fetch).toHaveBeenCalledTimes(3);
  for (const [url, init] of fetch.mock.calls) {
    expect(new URL(url).origin).toBe(location.origin);
    expect(new URL(url).searchParams.has("token")).toBe(false);
    expect(new URL(url).hash).toBe("");
    expect(init.headers).toEqual({ Authorization: "Bearer tok" });
  }
});

function observePreviewResources() {
  const subscribe = useSessionStore.subscribe;
  const unsubscribed = vi.fn();
  vi.spyOn(useSessionStore, "subscribe").mockImplementation(listener => {
    const stop = subscribe(listener);
    return () => { unsubscribed(); stop(); };
  });
  const timers = vi.getTimerCount();
  return () => {
    expect(unsubscribed).toHaveBeenCalledOnce();
    expect(vi.getTimerCount()).toBe(timers);
  };
}

it.each([
  ["alias", "new blank"], ["alias", "close"], ["alias.svg", "account"], ["alias", "exit"], ["alias", "navigate"],
])("opens PDF alias %s at its requested page and retires it on %s", async (alias, reason) => {
  const fetch = vi.fn(async () => new Response("bytes", { headers: {
    "content-type": "application/pdf", "content-disposition": 'inline; filename="report.pdf"',
  } }));
  vi.stubGlobal("fetch", fetch);
  const tab = { document: { title: "" }, location: { replace: vi.fn(), href: "about:blank" }, closed: false, close: vi.fn() };
  vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
  vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:pdf");
  const revoke = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  const endpoint = `/api/sessions/archived/files?path=${alias}&preview=true`;
  render(<MessageBubble sessionId="archived" message={{ role: "assistant", type: "text",
    content: `[Report](${endpoint}&token=old#page=3)` }} />);
  vi.useFakeTimers();
  try {
    const expectReleased = observePreviewResources();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Report" })));
    expect(fetch).toHaveBeenCalledWith(location.origin + endpoint, expect.anything());
    expect(tab.location.replace).toHaveBeenCalledWith("blob:pdf#page=3");
    if (reason === "new blank") {
      tab.document = { title: "" };
    } else {
      tab.document = { title: "Viewer" };
      Object.defineProperty(tab.location, "href", {
        configurable: true, get() { throw new DOMException("Viewer", "SecurityError"); },
      });
      await vi.advanceTimersByTimeAsync(1000);
      expect(revoke).not.toHaveBeenCalled();
      Object.defineProperty(tab.location, "href", { value: "blob:pdf#page=5", writable: true });
      await vi.advanceTimersByTimeAsync(1000);
      expect(revoke).not.toHaveBeenCalled();
      if (reason === "close") tab.closed = true;
      if (reason === "navigate") tab.location.href = location.origin + "/other";
      if (reason === "account") act(() => useSessionStore.setState(s => ({ accountGeneration: s.accountGeneration + 1 })));
      if (reason === "exit") window.dispatchEvent(new Event("pagehide"));
    }
    await vi.advanceTimersByTimeAsync(2000);
    expect(tab.close).not.toHaveBeenCalled();
    expect(revoke).toHaveBeenCalledOnce();
    window.dispatchEvent(new Event("pagehide"));
    expect(revoke).toHaveBeenCalledExactlyOnceWith("blob:pdf");
    expectReleased();
  } finally {
    window.dispatchEvent(new Event("pagehide"));
    vi.useRealTimers();
  }
});

it.each(["closed", "navigated"])("drops a preview fallback when its blank tab %s before the first poll", async reason => {
  const pending = deferred<Response>();
  vi.stubGlobal("fetch", () => pending.promise);
  const tab = { document: { title: "" }, closed: false, close: vi.fn() };
  vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
  vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:file");
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  render(<MessageBubble sessionId="archived" message={{ role: "assistant", type: "text",
    content: "[Alias](/api/sessions/archived/files?path=alias.pdf&preview=true)" }} />);
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Alias" }));
    if (reason === "closed") tab.closed = true;
    else tab.document = { title: "New page" };
    pending.resolve(new Response("<report/>", { headers: { "content-type": "application/xml" } }));
  });
  expect(click).not.toHaveBeenCalled();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("downloads the original from an SVG attachment beside its preview", async () => {
  vi.stubGlobal("fetch", async () => new Response("<svg/>", { headers: { "content-type": "image/svg+xml" } }));
  vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:file");
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  render(attachment("photo.svg", "image/svg+xml"));
  fireEvent.click(screen.getByRole("button", { name: "Download photo.svg" }));
  await waitFor(() => expect(click).toHaveBeenCalledOnce());
  expect(click.mock.contexts[0]).toMatchObject({ href: "blob:file", download: "photo.svg" });
});

it.each([true, false])("downloads a preview link served as an attachment (pop-ups allowed: %s)", async allowed => {
  vi.stubGlobal("fetch", async () => new Response("<report/>", { headers: {
    "content-type": "application/xml", "content-disposition": 'attachment; filename="report.xml"',
  } }));
  const tab = { document: { title: "" }, location: { replace: vi.fn() }, closed: false, close: vi.fn() };
  vi.spyOn(window, "open").mockReturnValue(allowed ? tab as unknown as Window : null);
  vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:download");
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  render(<MessageBubble sessionId="archived" message={{ role: "assistant", type: "text",
    content: "[Alias](/api/sessions/archived/files?path=alias.pdf&preview=true)" }} />);
  fireEvent.click(screen.getByRole("button", { name: "Alias" }));
  await waitFor(() => expect(click).toHaveBeenCalledOnce());
  expect(click.mock.contexts[0]).toMatchObject({ href: "blob:download", download: "report.xml" });
  expect(tab.close).toHaveBeenCalledTimes(allowed ? 1 : 0);
  expect(tab.location.replace).not.toHaveBeenCalled();
  expect(screen.queryByRole("alert")).toBeNull();
});

it("reports a blocked preview only after the server confirms an inline PDF", async () => {
  const fetch = vi.fn(async () => new Response("bytes", { headers: {
    "content-type": "application/pdf", "content-disposition": 'inline; filename="report.pdf"',
  } }));
  vi.stubGlobal("fetch", fetch);
  vi.spyOn(window, "open").mockReturnValue(null);
  const create = vi.spyOn(URL, "createObjectURL");
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  render(<MessageBubble sessionId="archived" message={{ role: "assistant", type: "text",
    content: "[Alias](/api/sessions/archived/files?path=alias&preview=true)" }} />);
  fireEvent.click(screen.getByRole("button", { name: "Alias" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Allow pop-ups");
  expect(fetch).toHaveBeenCalledOnce();
  expect(create).not.toHaveBeenCalled();
  expect(click).not.toHaveBeenCalled();
});

it("uses a named download for a protected Markdown link, preserving an authored web link", async () => {
  const fetch = vi.fn(async () => new Response("file", { headers: {
    "content-disposition": "attachment; filename*=utf-8''report%20one.txt",
  } }));
  vi.stubGlobal("fetch", fetch);
  vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:download");
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  render(<MessageBubble sessionId="archived" message={{ role: "assistant", type: "text",
    content: "[Report](/api/sessions/archived/attachments/id?token=old) [Help](/help)" }} />);
  expect(screen.getByRole("link", { name: "Help" })).toHaveAttribute("href", "/help");
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Report" }));
  await waitFor(() => expect(click).toHaveBeenCalledOnce());
  expect(fetch).toHaveBeenCalledWith(`${location.origin}/api/sessions/archived/attachments/id`,
    expect.objectContaining({ headers: { Authorization: "Bearer tok" } }));
  expect(click.mock.contexts[0]).toMatchObject({ download: "report one.txt" });
});

it("reauthorizes the original image after preview and closes the new tab on denial", async () => {
  const fetch = vi.fn()
    .mockResolvedValueOnce(new Response("image", { headers: { "content-type": "image/png" } }))
    .mockResolvedValueOnce(new Response("", { status: 403 }));
  vi.stubGlobal("fetch", fetch);
  const tab = { document: { title: "" }, closed: false, close: vi.fn() };
  vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
  const create = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:thumbnail");
  const revoke = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  const view = render(attachment("photo.png", "image/png"));
  await waitFor(() => expect(screen.getByAltText("photo.png")).toHaveAttribute("src", "blob:thumbnail"));
  fireEvent.click(screen.getByRole("button", { name: "photo.png" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("403");
  expect(tab.close).toHaveBeenCalledOnce();
  expect(create).toHaveBeenCalledOnce();
  view.unmount();
  expect(revoke).toHaveBeenCalledExactlyOnceWith("blob:thumbnail");
});

it("does not turn an SVG into a same-origin document when opening the original", async () => {
  vi.stubGlobal("fetch", async () => new Response("<svg/>", { headers: { "Content-Type": "image/svg+xml" } }));
  const tab = { document: document.implementation.createHTMLDocument(), opener: window, closed: false, close: vi.fn() };
  vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
  const create = vi.spyOn(URL, "createObjectURL");
  render(attachment("photo.svg", "image/svg+xml"));
  fireEvent.click(screen.getByRole("button", { name: "photo.svg" }));
  await waitFor(() => expect(tab.document.querySelector("img")?.src).toMatch(/^data:image\/svg\+xml;/));
  expect(tab.opener).toBeNull();
  expect(create).not.toHaveBeenCalled();
});

it.each(["navigation", "cross-origin navigation", "account change"])("restores a reloaded image and releases it on %s", async reason => {
  vi.stubGlobal("fetch", async () => new Response("image", { headers: { "content-type": "image/png" } }));
  const tab = {
    document: document.implementation.createHTMLDocument(), closed: false, close: vi.fn(),
    location: { href: "about:blank", replace(href: string) { this.href = href; } },
  };
  vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
  vi.spyOn(URL, "createObjectURL").mockReturnValueOnce("blob:thumbnail").mockReturnValue("blob:original");
  const revoke = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  const view = render(attachment("photo.png", "image/png"));
  await waitFor(() => expect(screen.getByAltText("photo.png")).toHaveAttribute("src", "blob:thumbnail"));
  vi.useFakeTimers();
  try {
    const expectReleased = observePreviewResources();
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "photo.png" })));
    view.unmount();
    expect(tab.document.images[0]?.src).toBe("blob:original");
    tab.document = document.implementation.createHTMLDocument();
    await vi.advanceTimersByTimeAsync(1000);
    expect(tab.document.images[0]?.src).toBe("blob:original");
    expect(revoke).toHaveBeenCalledExactlyOnceWith("blob:thumbnail");
    if (reason === "navigation") tab.location.href = "about:blank";
    else if (reason === "account change") useSessionStore.setState(s => ({ accountGeneration: s.accountGeneration + 1 }));
    const next = document.implementation.createHTMLDocument();
    tab.document = next;
    if (reason === "cross-origin navigation") {
      Object.defineProperty(tab, "document", { get() { throw new DOMException("Cross-origin", "SecurityError"); } });
    }
    await vi.advanceTimersByTimeAsync(2000);
    expect(next.images).toHaveLength(0);
    expectReleased();
    expect(revoke).toHaveBeenCalledTimes(2);
    window.dispatchEvent(new Event("pagehide"));
    expect(revoke).toHaveBeenCalledTimes(2);
    expect(revoke).toHaveBeenLastCalledWith("blob:original");
    expect(tab.close).not.toHaveBeenCalled();
  } finally {
    window.dispatchEvent(new Event("pagehide"));
    vi.useRealTimers();
  }
});
