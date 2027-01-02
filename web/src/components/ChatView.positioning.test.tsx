import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { ChatView } from "./ChatView";
import { mockChatItemLayout, mockChatViewport } from "./chatViewport.test-support";
import { useSessionStore, type Message, type SessionInfo } from "../stores/sessionStore";
import { applyTranscript } from "../lib/transcript";
import { useLayoutEffect } from "react";
import { handleWsMessage } from "../hooks/useWebSocket";

// Remount the real list independently of the conversation that owns the read.
const list = vi.hoisted(() => ({ replace: () => {} }));
vi.mock("react-virtuoso", async (original) => {
  const library = await original<typeof import("react-virtuoso")>();
  const { useState } = await import("react");
  return { ...library, Virtuoso(props: React.ComponentProps<typeof library.Virtuoso>) {
    const [generation, change] = useState(0);
    useLayoutEffect(() => { list.replace = () => change(value => value + 1); }, []);
    return <library.Virtuoso {...props} key={generation} />;
  } };
});

const session = { id: "position", name: "Position", status: "idle", backend: "codex",
  working_dir: "/tmp", archived: false, created_at: "2026-11-17" } as SessionInfo;
const messages = (first = 1, tail = "Saved row 14"): Message[] => Array.from({ length: 15 }, (_, index) => ({
  role: "assistant", type: "text", seq: index ? index + 9 : first, content: index === 14 ? tail : `Saved row ${index}`,
}));
function install(first = 1, tail?: string) {
  applyTranscript(session.id, { messages: messages(first, tail), oldest_loaded_seq: first, next_message_seq: 24 });
}

beforeEach(() => {
  mockChatViewport(); mockChatItemLayout();
  useSessionStore.getState().setToken("");
  useSessionStore.setState({ activeSessionId: session.id, mainView: "chat", sessions: [session],
    archivedSessions: [], agents: [], credentials: [], messages: {},
    messageWindows: {}, oldestSeq: {}, hasMoreMessages: {}, lastAppliedSeq: {},
    streamingText: {}, streamingItems: {}, pendingQuestions: {}, subagents: {}, dispatchStates: {}, dispatchUnavailable: {} });
  install();
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

// Drive the public viewport geometry and frame timing with real Virtuoso
// rendering. The reported extent can lag the actual last row.
function layout(headerHeight?: number) {
  let serial = 0;
  let tailHeight = 80;
  let reportedTailHeight: number | undefined;
  let clampBottom = false;
  let hidden = false;
  let deferredScrollEvents = false;
  let beforeRowsCommit: (() => void) | undefined;
  const frames = new Map<number, FrameRequestCallback>();
  const observations = new Map<ResizeObserver, { callback: ResizeObserverCallback; elements: Map<Element, string | null> }>();
  const rectangle = vi.mocked(HTMLElement.prototype.getBoundingClientRect).getMockImplementation()!;
  const footerHeight = (element: HTMLElement) => element.querySelector("[data-chat-footer]")?.childElementCount ? 120 : 0;
  vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    const viewport = this.closest(".chat-messages");
    if (headerHeight !== undefined && viewport && this.dataset.messageKey === "message:1") {
      return new DOMRect(0, viewport.getBoundingClientRect().top + headerHeight - viewport.scrollTop, 800, 80);
    }
    const top = 1120 - (viewport?.scrollTop ?? 0);
    if (this.dataset.index === "14") return new DOMRect(0, top, 800, tailHeight);
    if (this.firstElementChild?.hasAttribute("data-chat-footer")) {
      return new DOMRect(0, top + tailHeight, 800, footerHeight(this));
    }
    return rectangle.call(this);
  });
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
    const id = ++serial;
    frames.set(id, callback);
    return id;
  });
  vi.stubGlobal("cancelAnimationFrame", (id: number) => { frames.delete(id); });
  vi.stubGlobal("ResizeObserver", class implements ResizeObserver {
    constructor(callback: ResizeObserverCallback) { observations.set(this, { callback, elements: new Map() }); }
    observe(element: Element) {
      observations.get(this)!.elements.set(element, null);
    }
    unobserve(element: Element) { observations.get(this)!.elements.delete(element); }
    disconnect() { observations.get(this)!.elements.clear(); }
  });
  vi.spyOn(HTMLElement.prototype, "clientHeight", "get").mockImplementation(function (this: HTMLElement) {
    return this.classList.contains("chat-messages") ? 600 : 0;
  });
  vi.spyOn(HTMLElement.prototype, "scrollHeight", "get").mockImplementation(function (this: HTMLElement) {
    return this.classList.contains("chat-messages") ? 1120 + (reportedTailHeight ?? tailHeight) + footerHeight(this) : 0;
  });
  function CommitProbe() {
    const rows = useSessionStore((state) => state.messages[session.id]);
    // ChatView has installed its current operation/projection in its layout effects;
    // Virtuoso's published props still owe their nested React row commit.
    useLayoutEffect(() => { beforeRowsCommit?.(); }, [rows]);
    return null;
  }
  const view = render(<><ChatView sendMessage={vi.fn()} interrupt={vi.fn()} answerQuestion={vi.fn()}
    connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} /><CommitProbe /></>);
  const viewport = view.container.querySelector<HTMLElement>(".chat-messages")!;
  const writes: { top: number; hidden: boolean }[] = [];
  viewport.scrollTo = (optionsOrX?: ScrollToOptions | number, y?: number) => {
    const top = typeof optionsOrX === "number" ? y ?? 0 : optionsOrX?.top ?? 0;
    viewport.scrollTop = Math.max(0, Math.min(clampBottom ? 500 : viewport.scrollHeight - 600, top));
    writes.push({ top: viewport.scrollTop, hidden: viewport.style.visibility === "hidden" });
    if (!deferredScrollEvents) fireEvent.scroll(viewport);
  };
  const tick = (deliverResize = true) => act(() => {
    const batch = [...frames.values()]; frames.clear();
    for (const callback of batch) callback(performance.now());
    if (!deliverResize) return;
    for (const [observer, { callback, elements }] of observations) for (const [element, previous] of elements) {
      const signature = Array.from(element.children).map((child) => (child as HTMLElement).dataset.index ?? "").join(",");
      if (signature === previous) continue;
      elements.set(element, signature);
      callback([{ target: element } as ResizeObserverEntry], observer);
    }
  });
  return { viewport, view, writes, tick,
    deferScrollEvents: (defer: boolean) => { deferredScrollEvents = defer; },
    beforeRowsCommit: (callback: () => void) => { beforeRowsCommit = callback; },
    reportExtent: (value?: number) => act(() => {
      reportedTailHeight = value;
      const size = { blockSize: viewport.clientHeight, inlineSize: viewport.clientWidth };
      const entry = { target: viewport, contentRect: viewport.getBoundingClientRect(),
        contentBoxSize: [size], borderBoxSize: [size], devicePixelContentBoxSize: [size] };
      for (const [observer, { callback, elements }] of observations) {
        if (elements.has(viewport)) callback([entry], observer);
      }
    }),
    visibility: (value: boolean) => act(() => { hidden = value; document.dispatchEvent(new Event("visibilitychange")); }),
    clamp: (clamp: boolean) => { clampBottom = clamp; },
    takeFrames: () => { const batch = [...frames.values()]; frames.clear(); return batch; },
    settle: (deliverResize = true) => { for (let i = 0; i < 16; i++) tick(deliverResize); },
    height: (value: number) => { tailHeight = value; } };
}

it("reveals a same-height same-tail window without waiting for a natural resize", () => {
  const browser = layout(); browser.settle();
  expect(browser.viewport).toBeVisible();
  browser.writes.length = 0;
  act(() => install(5));
  expect(browser.viewport, "a real window withdraws its predecessor's reveal before probing").not.toBeVisible();
  browser.settle(false);
  expect(browser.viewport).toBeVisible();
  expect(browser.viewport.scrollTop).toBe(600);
  expect(browser.writes.every((write) => write.hidden)).toBe(true);
});

it("keeps a ready viewport visible and following on a same-window chat pane return", () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "performance"] });
  const browser = layout();
  act(() => vi.advanceTimersByTime(1990));
  browser.settle();
  expect(browser.viewport).toBeVisible();
  expect(browser.viewport.scrollTop).toBe(600);
  act(() => useSessionStore.getState().openManage("schedules"));
  browser.writes.length = 0;
  browser.height(180);
  act(() => useSessionStore.getState().showChat());
  expect(browser.viewport).toBeVisible();
  act(() => vi.advanceTimersByTime(20));
  for (let frame = 0; frame < 16; frame++) {
    browser.tick(false);
    act(() => vi.advanceTimersByTime(20));
  }
  expect(browser.viewport.scrollTop).toBe(700);
  expect(browser.writes.every((write) => !write.hidden)).toBe(true);
  expect(browser.view.queryByText(/Automatic positioning did not finish/)).toBeNull();
});

it.each(["ready", "preparing"])("pages on a single top report after a same-window return only if already %s", async (phase) => {
  useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    if (input.includes("before_seq=")) reads.push(new URL(input, "http://localhost").searchParams.get("before_seq")!);
    return Response.json({ messages: [], oldest_loaded_seq: 1, has_more_messages: false });
  }));
  const browser = layout();
  if (phase === "ready") browser.settle();
  expect(browser.viewport.scrollTop).toBe(phase === "ready" ? 600 : 0);
  act(() => useSessionStore.getState().openManage("schedules"));
  act(() => useSessionStore.getState().showChat());
  expect(reads).toEqual([]);
  await act(async () => {
    browser.viewport.scrollTop = 0;
    fireEvent.scroll(browser.viewport);
  });
  expect(reads).toEqual([]);
});

it.each(["release", "hide"])("holds a returned page through stationary contact until %s", async (end) => {
  vi.useFakeTimers({ toFake: ["performance"] });
  useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    if (input.includes("before_seq=")) reads.push(input);
    return Response.json({ messages: [{ role: "user", type: "text", seq: 0, content: "Older" }],
      oldest_loaded_seq: 0, has_more_messages: false });
  }));
  const browser = layout();
  browser.settle();
  const touch = { identifier: 2, clientY: 300 };
  fireEvent.touchStart(browser.viewport, { touches: [touch] });
  await act(async () => fireEvent.click(browser.view.getByRole("button", { name: "Load earlier messages" })));
  browser.settle();
  expect(reads).toHaveLength(1);
  expect(useSessionStore.getState().oldestSeq[session.id]).toBe(1);
  expect(browser.view.getByRole("button", { name: "Loading earlier messages…" })).toHaveAttribute("aria-disabled", "true");
  if (end === "hide") {
    browser.visibility(true);
    await act(async () => {});
    expect(browser.view.getByRole("button", { name: "Load earlier messages" })).toBeEnabled();
    browser.visibility(false);
  }
  fireEvent.touchEnd(browser.viewport, { touches: [], changedTouches: [touch] });
  browser.settle();
  await act(async () => {});
  expect(useSessionStore.getState().oldestSeq[session.id]).toBe(1);
  vi.advanceTimersByTime(200);
  browser.settle();
  await act(async () => {});
  expect(useSessionStore.getState().oldestSeq[session.id]).toBe(end === "hide" ? 1 : 0);
  expect(reads).toHaveLength(1);
});

it("waits for the replacement scroller's own touch and reading handoff before publishing once", async () => {
  vi.useFakeTimers({ toFake: ["performance"] });
  useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    if (input.includes("before_seq=")) reads.push(input);
    return Response.json({ messages: [{ role: "user", type: "text", seq: 0, content: "Older" }],
      oldest_loaded_seq: 0, has_more_messages: false });
  }));
  const browser = layout();
  browser.settle();
  browser.viewport.scrollTop = 240;
  const a = { identifier: 11, clientY: 300 };
  const b = { identifier: 12, clientY: 400 };
  fireEvent.touchStart(browser.viewport, { touches: [a] });
  await act(async () => fireEvent.click(browser.view.getByRole("button", { name: "Load earlier messages" })));
  act(() => list.replace());
  const next = browser.view.container.querySelector<HTMLElement>(".chat-messages")!;
  expect(next).not.toBe(browser.viewport);
  fireEvent.touchStart(next, { touches: [b] });
  fireEvent.touchEnd(window, { touches: [], changedTouches: [a] });
  vi.advanceTimersByTime(200);
  browser.settle();
  await act(async () => {});
  expect(useSessionStore.getState().oldestSeq[session.id]).toBe(1);
  const publications: number[] = [];
  const unsubscribe = useSessionStore.subscribe((state, previous) => {
    if (state.oldestSeq[session.id] !== previous.oldestSeq[session.id]) publications.push(next.scrollTop);
  });
  try {
    fireEvent.touchEnd(next, { touches: [], changedTouches: [b] });
    vi.advanceTimersByTime(200);
    browser.settle();
    await act(async () => {});
    expect(publications).toEqual([240]);
    expect(reads).toHaveLength(1);
  } finally {
    unsubscribe();
  }
});

it("accepts PageUp at physical top but ignores passive scroll reports", async () => {
  useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    if (input.includes("before_seq=")) reads.push(input);
    return new Response(null, { status: 503 });
  }));
  const browser = layout();
  browser.settle();
  browser.viewport.scrollTop = 0;
  fireEvent.scroll(browser.viewport);
  expect(reads).toHaveLength(0);
  await act(async () => fireEvent.keyDown(browser.viewport, { key: "PageUp" }));
  expect(reads).toHaveLength(1);
});

it("prefetches on upward entry within half a viewport of body text, excluding the header", async () => {
  useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    if (input.includes("before_seq=")) reads.push(input);
    return new Response(null, { status: 503 });
  }));
  const browser = layout(50);
  browser.settle();
  const viewport = browser.viewport;
  const move = async (top: number) => {
    fireEvent.wheel(viewport, { deltaY: top - viewport.scrollTop });
    viewport.scrollTop = top;
    await act(async () => fireEvent.scroll(viewport));
  };
  await move(370);
  expect(reads).toHaveLength(0);
  await move(320);
  expect(reads).toHaveLength(1);
});

it("preserves a failed paging stop on the same-window return until manual success despite genuine departure", async () => {
  useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    if (input.includes("before_seq=")) reads.push(input);
    return Response.json({ detail: "History temporarily unavailable" }, { status: 503 });
  }));
  const browser = layout();
  browser.settle();
  const scroll = (top: number) => act(async () => {
    browser.viewport.scrollTop = top;
    fireEvent.scroll(browser.viewport);
  });
  fireEvent.keyDown(browser.viewport, { key: "PageUp" });
  await scroll(0);
  fireEvent.keyUp(browser.viewport, { key: "PageUp" });
  expect(reads).toHaveLength(1);
  act(() => useSessionStore.getState().openManage("schedules"));
  act(() => useSessionStore.getState().showChat());
  fireEvent.keyDown(browser.viewport, { key: "PageUp" });
  await scroll(0);
  fireEvent.keyUp(browser.viewport, { key: "PageUp" });
  expect(reads).toHaveLength(1);
  await act(async () => fireEvent.click(browser.view.getByRole("button", { name: "Load earlier messages" })));
  expect(reads).toHaveLength(2);
  browser.height(180);
  await scroll(650);
  fireEvent.keyDown(browser.viewport, { key: "PageUp" });
  await scroll(0);
  fireEvent.keyUp(browser.viewport, { key: "PageUp" });
  expect(reads).toHaveLength(2);
});

it.each(["root", "native"])("reveals the normal same-tail window during zero-publication %s output", (kind) => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "performance"] });
  useSessionStore.getState().updateSessionStatus(session.id, "running");
  const attempt = { request_id: "r", attempt_id: "a" };
  const native = { thread_id: "root", root_thread_id: "root", turn_id: "turn", root_turn_id: "turn", item_id: "item" };
  const runtime_metadata = kind === "native" ? { ...attempt, native } : attempt;
  const send = (content: string) =>
    handleWsMessage({ type: "assistant_delta", session_id: session.id, content, runtime_metadata });
  handleWsMessage({ type: "attempt_started", session_id: session.id, ...attempt });
  send("x".repeat(70 * 1024));
  const browser = layout();
  browser.settle();
  expect(browser.viewport).toBeVisible();
  const shown = browser.view.getByTestId("streaming-text").textContent;
  expect(shown).toMatch(/x{10}…/);
  browser.writes.length = 0;

  act(() => install(5));
  expect(browser.viewport).not.toBeVisible();
  const before = useSessionStore.getState();
  act(() => { for (let index = 0; index < 20; index++) send("y"); });
  expect(useSessionStore.getState()).toBe(before);
  for (let frame = 0; frame < 16 && browser.viewport.style.visibility === "hidden"; frame++) {
    act(() => vi.advanceTimersByTime(16));
    browser.tick(false); // Size notifications stay withheld while normal positioning completes.
  }
  expect(browser.viewport).toBeVisible();
  expect(browser.viewport.scrollTop).toBe(720);
  expect(browser.view.getByTestId("streaming-text").textContent).toBe(shown);
  expect(browser.writes.every((write) => write.hidden)).toBe(true);
  act(() => vi.advanceTimersByTime(2000));
  expect(browser.view.queryByText(/Automatic positioning did not finish/)).toBeNull();
});

it("cannot authorize new same-key same-height text from an old DOM commit", () => {
  const browser = layout(); browser.clamp(true); browser.settle();
  expect(browser.view.getByText("Saved row 14")).toBeInTheDocument();
  const callbacks = browser.takeFrames();
  browser.writes.length = 0;
  act(() => {
    install(5, "New tail text with the same key and height");
    expect(browser.view.queryByText("New tail text with the same key and height")).toBeNull();
    for (const callback of callbacks) callback(performance.now());
    expect(browser.writes).toEqual([]);
  });
  expect(browser.viewport).not.toBeVisible();
  expect(browser.view.getByText("New tail text with the same key and height")).toBeInTheDocument();
  browser.clamp(false); browser.settle();
  expect(browser.viewport).toBeVisible();
  expect(browser.viewport.scrollTop).toBe(600);
});

it.each([1, 5])("checks the current operation against the old row commit before measuring same-key same-height text (first=%s)", (first) => {
  const browser = layout(); browser.clamp(true); browser.settle();
  let checked = false;
  browser.beforeRowsCommit(() => {
    if (checked) return;
    checked = true;
    expect(browser.view.queryByText("New tail text with the same key and height")).toBeNull();
    const oldRow = browser.view.getByText("Saved row 14").closest<HTMLElement>("[data-index]")!;
    const measurement = vi.mocked(HTMLElement.prototype.getBoundingClientRect);
    const measuredBefore = measurement.mock.contexts.length;
    browser.viewport.scrollTop = browser.viewport.scrollHeight - browser.viewport.clientHeight;
    const currentFrames = browser.takeFrames();
    expect(currentFrames.length).toBeGreaterThan(0);
    browser.deferScrollEvents(true);
    for (const frame of currentFrames) frame(performance.now());
    browser.deferScrollEvents(false);
    expect(measurement.mock.contexts.slice(measuredBefore).filter((element) => element === oldRow),
      "old committed text cannot supply the current operation's physical measurement").toEqual([]);
    expect(browser.viewport).not.toBeVisible();
  });
  act(() => install(first, "New tail text with the same key and height"));
  expect(checked).toBe(true);
  expect(browser.view.getByText("New tail text with the same key and height")).toBeInTheDocument();
  browser.clamp(false); browser.settle();
  expect(browser.viewport).toBeVisible();
  expect(browser.viewport.scrollTop).toBe(600);
});

it("waits for a new extent before revealing the latest accepted text", () => {
  const browser = layout(); browser.settle();
  browser.reportExtent(80); browser.height(180);
  act(() => install(5, "Earlier replacement"));
  browser.settle();
  expect(browser.viewport).not.toBeVisible();
  act(() => install(5, "Latest replacement"));
  browser.settle();
  expect(browser.viewport).not.toBeVisible();
  browser.reportExtent(); browser.settle();
  expect(browser.viewport).toBeVisible();
  expect(browser.view.getByText("Latest replacement")).toBeVisible();
  expect(browser.viewport.scrollTop).toBe(700);
  expect(browser.writes.every((write) => write.hidden)).toBe(true);
});

it("accepts late geometry while hidden without revealing or writing until resume", () => {
  const browser = layout(); browser.settle();
  browser.reportExtent(80); browser.height(180);
  act(() => install(5)); browser.settle();
  expect(browser.viewport).not.toBeVisible();
  browser.visibility(true);
  const top = browser.viewport.scrollTop;
  browser.writes.length = 0;
  browser.reportExtent(); browser.settle();
  expect(browser.writes).toEqual([]);
  expect(browser.viewport.scrollTop).toBe(top);
  expect(browser.viewport).not.toBeVisible();
  browser.visibility(false); browser.settle();
  expect(browser.viewport).toBeVisible();
  expect(browser.viewport.scrollTop).toBe(700);
});

it("does not let a pre-pause frame consume the resumed position's frame", () => {
  const browser = layout(); browser.clamp(true); browser.tick();
  const callbacks = browser.takeFrames();
  expect(callbacks.length).toBeGreaterThan(0);
  browser.visibility(true); browser.visibility(false);
  browser.writes.length = 0;
  act(() => { for (const callback of callbacks) callback(performance.now()); });
  expect(browser.writes, "cancelled frames cannot write or displace the current frame").toEqual([]);
  browser.clamp(false); browser.settle();
  expect(browser.viewport).toBeVisible();
  expect(browser.viewport.scrollTop).toBe(600);
});

it.each(["before commit", "after commit"])("retires old measurement frames on A→B→A %s", (delivery) => {
  const browser = layout(); browser.settle();
  browser.clamp(true); browser.height(180);
  act(() => install(5));
  for (let i = 0; i < 3; i++) browser.tick();
  // Queue the opening's own position check through its viewport observer.
  // Virtuoso can finish its measurements within the resize callback.
  browser.reportExtent();
  expect(browser.viewport).not.toBeVisible();
  const callbacks = browser.takeFrames();
  expect(callbacks.length).toBeGreaterThan(0);
  browser.writes.length = 0;
  act(() => {
    useSessionStore.getState().setActiveSessionId("other");
    useSessionStore.getState().setActiveSessionId(session.id);
    if (delivery === "before commit") for (const callback of callbacks) callback(performance.now());
  });
  if (delivery === "after commit") act(() => { for (const callback of callbacks) callback(performance.now()); });
  expect(browser.writes).toEqual([]);
  browser.clamp(false);
  browser.settle();
  const viewport = browser.view.container.querySelector<HTMLElement>(".chat-messages")!;
  expect(viewport).toBeVisible();
});

it.each(["overlap", "lost member"])("decides short-page continuation once after %s", async kind => {
  vi.useFakeTimers({ toFake: ["performance"] });
  install(5);
  useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    if (input.includes("before_seq=")) reads.push(input);
    return Response.json({ messages: [{ role: "user", type: "text", seq: 4, content: "Earlier" }],
      oldest_loaded_seq: 4, has_more_messages: true });
  }));
  const browser = layout();
  browser.settle();
  const viewport = browser.viewport;
  fireEvent.wheel(viewport, { deltaY: -600 });
  viewport.scrollTop = 0;
  await act(async () => fireEvent.scroll(viewport));
  expect(reads).toHaveLength(1);
  browser.settle();
  // Model a visible activity that disappears while the containing row survives.
  const row = viewport.querySelector<HTMLElement>('[data-message-key="message:5"]')!;
  const member = row.querySelector<HTMLElement>(".msg-content")!;
  if (kind === "lost member") {
    row.getBoundingClientRect = () => new DOMRect(0, 50, 800, 80);
    member.dataset.activitySeq = "5";
    member.getBoundingClientRect = () => new DOMRect(0, 70, 800, 20);
  }
  const unsubscribe = useSessionStore.subscribe(state => {
    if (state.oldestSeq[session.id] === 4) delete member.dataset.activitySeq;
  });
  if (kind === "overlap") act(() => useSessionStore.getState().addMessage(session.id, { role: "user", type: "text", seq: 4, content: "Earlier" }));
  const rows = useSessionStore.getState().messages[session.id];
  vi.advanceTimersByTime(200);
  browser.settle();
  await act(async () => {});
  browser.settle();
  expect(useSessionStore.getState().oldestSeq[session.id]).toBe(4);
  unsubscribe();
  if (kind === "overlap") {
    expect(useSessionStore.getState().messages[session.id]).toBe(rows);
    expect(reads.map(url => new URL(url, "http://localhost").searchParams.get("before_seq"))).toEqual(["5", "4"]);
    await act(async () => fireEvent.scroll(viewport));
    browser.settle();
    expect(reads).toHaveLength(2);
    return;
  }
  else {
    expect(browser.view.queryByText(/previous reading position is unavailable/)).toBeVisible();
    expect(viewport.scrollTop).toBe(0);
  }
  await act(async () => fireEvent.scroll(viewport));
  expect(reads).toHaveLength(1);
  await act(async () => fireEvent.click(browser.view.getByRole("button", { name: "Load earlier messages" })));
  expect(reads).toHaveLength(2);
});

it.each(["release", "renew", "tail", "reverse", "reverse resize", "cancel", "hide", "unmount", "reconnect", "append", "new thumb", "scrollbar down"])(
  "settles the original short-page opportunity only once after %s", async action => {
    vi.useFakeTimers({ toFake: ["performance"] });
    install(5);
    useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
    const reads: number[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      const cursor = new URL(input, "http://localhost").searchParams.get("before_seq");
      if (!cursor) return Response.json({});
      reads.push(Number(cursor));
      const seq = Number(cursor) - 1;
      return Response.json({ messages: [{ role: "assistant", type: "thinking", body_state: "inline", seq }],
        oldest_loaded_seq: seq, has_more_messages: true });
    }));
    const browser = layout();
    browser.settle();
    const viewport = browser.viewport;
    const finger = { identifier: 7, clientX: 20, clientY: 100 };
    if (action === "tail") {
      fireEvent.wheel(viewport, { deltaY: -600, cancelable: false });
    } else {
      fireEvent.touchStart(viewport, { touches: [finger] });
      fireEvent.touchMove(viewport, { touches: [{ ...finger, clientY: 250 }] });
      viewport.scrollTop = 450;
      fireEvent.scroll(viewport);
      fireEvent.touchEnd(viewport, { touches: [], changedTouches: [finger] });
      expect(reads).toEqual([]);
      // Inertia crosses the threshold only after release.
    }
    viewport.scrollTop = 0;
    await act(async () => fireEvent.scroll(viewport));
    expect(reads).toEqual([5]);
    if (action === "renew") {
      fireEvent.keyDown(viewport, { key: "PageDown" });
      fireEvent.keyUp(viewport, { key: "PageDown" });
      fireEvent.keyDown(viewport, { key: "Home" });
      fireEvent.keyUp(viewport, { key: "Home" });
      expect(reads).toEqual([5]);
    }
    vi.advanceTimersByTime(200);
    browser.settle();
    await act(async () => {});
    expect(useSessionStore.getState().oldestSeq[session.id]).toBe(4);
    if (action.startsWith("reverse")) {
      fireEvent.wheel(viewport, { deltaY: 50, cancelable: true });
      if (action === "reverse resize") browser.height(180);
    }
    if (action === "cancel") {
      fireEvent.touchStart(viewport, { touches: [finger] });
      fireEvent.touchCancel(viewport, { touches: [], changedTouches: [finger] });
    }
    if (action === "unmount") {
      browser.view.unmount();
      expect(browser.takeFrames()).toHaveLength(0);
      expect(reads).toEqual([5]);
      return;
    }
    if (action === "hide") { browser.visibility(true); browser.visibility(false); }
    if (action === "reconnect") act(() => {
      useSessionStore.setState({ connected: false });
      useSessionStore.setState({ connected: true });
    });
    if (action === "append") act(() => useSessionStore.getState().addMessage(session.id,
      { role: "assistant", type: "text", content: "Tail", seq: 24 }));
    const pointer = (type: string, clientY: number) => {
      const event = new MouseEvent(type, { bubbles: true, button: 0, clientX: 820, clientY });
      Object.defineProperties(event, { pointerId: { value: 4 }, pointerType: { value: "mouse" }, isPrimary: { value: true } });
      fireEvent(viewport, event);
    };
    if (action === "scrollbar down") {
      pointer("pointerdown", 10);
      viewport.scrollTop = 50;
      fireEvent.scroll(viewport);
      pointer("pointerup", 60);
    }
    browser.settle();
    await act(async () => {});
    browser.settle();
    await act(async () => {});
    browser.settle();
    const continues = ["release", "renew", "tail", "append", "new thumb"].includes(action);
    expect(reads).toEqual(continues ? [5, 4] : [5]);
    if (!continues) return;
    expect(useSessionStore.getState().oldestSeq[session.id]).toBe(3);
    if (action === "new thumb") {
      const first = viewport.querySelector<HTMLElement>('[data-message-key="message:5"]')!;
      first.getBoundingClientRect = () => new DOMRect(0, 50 - viewport.scrollTop, 800, 80);
      viewport.scrollTop = 420;
      fireEvent.scroll(viewport);
      pointer("pointerdown", 400);
      viewport.scrollTop = 80;
      fireEvent.scroll(viewport);
      pointer("pointerup", 60);
      expect(reads).toEqual([5, 4, 3]);
      return;
    }
    if (action === "tail") {
      fireEvent.wheel(viewport, { deltaY: -2, cancelable: false });
      expect(reads).toEqual([5, 4]);
      vi.advanceTimersByTime(600);
      fireEvent.wheel(viewport, { deltaY: -100, cancelable: false });
      expect(reads).toEqual([5, 4, 3]);
      return;
    }
    fireEvent.keyDown(viewport, { key: "PageUp", repeat: true });
    expect(reads).toEqual([5, 4]);
    fireEvent.keyUp(viewport, { key: "PageUp" });
    fireEvent.keyDown(viewport, { key: "PageUp" });
    expect(reads).toEqual([5, 4, 3]);
  });

it.each(["timeout", "malformed", "stalled", "zero", "bad overlap"])("requires manual recovery from a %s page", async failure => {
  vi.useFakeTimers({ toFake: ["performance"] });
  install(5);
  useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    const cursor = new URL(input, "http://localhost").searchParams.get("before_seq");
    if (!cursor) return Response.json({});
    reads.push(cursor);
    if (reads.length === 1 && failure === "timeout") throw new DOMException("Timed out", "TimeoutError");
    if (reads.length === 1 && failure === "bad overlap") {
      return Response.json({ messages: [messages(5)[0]], oldest_loaded_seq: 1, has_more_messages: false });
    }
    const seq = reads.length === 1 && failure === "zero" ? 0 :
      reads.length === 1 && failure === "stalled" ? 5 : Number(cursor) - 1;
    return Response.json({ messages: [{ role: "assistant", type: "thinking", seq, body_state: "inline" }],
      oldest_loaded_seq: seq, has_more_messages: reads.length === 1 && failure === "malformed" ? "false" : true });
  }));
  const browser = layout();
  browser.settle();
  const viewport = browser.viewport;
  viewport.scrollTop = 0;
  fireEvent.scroll(viewport);
  const settle = async () => {
    vi.advanceTimersByTime(200);
    await act(async () => {});
    browser.settle();
    await act(async () => {});
    browser.settle();
  };
  const up = async () => {
    fireEvent.keyDown(viewport, { key: "PageUp" });
    fireEvent.keyUp(viewport, { key: "PageUp" });
    await settle();
  };
  await up();
  await up();
  expect(reads).toEqual(["5"]);
  const button = browser.view.getByRole("button", { name: "Load earlier messages" });
  button.focus();
  expect(button).toHaveFocus();
  fireEvent.click(button);
  await settle();
  expect(reads).toEqual(["5", "5"]);
  expect(useSessionStore.getState().oldestSeq[session.id]).toBe(4);
  await up();
  expect(reads[2]).toBe("4");
});

it.each(["pen", "touch", "touch after layout", "layout before release", "clamp before release", "touch clamp", "tail growth", "clamp", "resize", "return thumb", "stationary clamp", "held thumb", "reconnect"])("checks paging input ownership for %s", async kind => {
  vi.useFakeTimers({ toFake: ["performance", "setTimeout", "clearTimeout"] });
  useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    if (input.includes("before_seq=")) reads.push(input);
    return new Response(null, { status: 503 });
  }));
  const browser = layout(50);
  browser.settle();
  const viewport = browser.viewport;
  const pointer = (type: string, x: number, y: number) => {
    const event = new MouseEvent(type, { bubbles: true, button: 0, clientX: x, clientY: y });
    Object.defineProperties(event, { pointerId: { value: 4 }, pointerType: { value: kind === "pen" ? "pen" : "mouse" },
      isPrimary: { value: true } });
    fireEvent(viewport, event);
  };
  if (kind === "touch after layout" || kind === "touch clamp" || kind.endsWith("before release")) {
    const finger = { identifier: 1, clientX: 30, clientY: 50 };
    fireEvent.touchStart(viewport, { touches: [finger] });
    fireEvent.touchMove(viewport, { touches: [{ ...finger, clientY: 150 }] });
    if (kind === "touch clamp") viewport.scrollTop = 0;
    if (!kind.endsWith("before release")) browser.reportExtent(kind === "touch clamp" ? -520 : 180);
    expect(reads).toHaveLength(0);
    viewport.scrollTop = kind === "clamp before release" ? 350 : 0;
    fireEvent.scroll(viewport);
    if (kind === "layout before release") browser.height(81);
    if (kind === "clamp before release") {
      browser.height(-520);
      viewport.scrollTop = 0;
    }
    fireEvent.touchEnd(viewport, { touches: [], changedTouches: [finger] });
  } else if (kind === "held thumb") {
    pointer("pointerdown", 820, 400);
    vi.advanceTimersByTime(800);
    viewport.scrollTop = 0;
    fireEvent.scroll(viewport);
    pointer("pointerup", 820, 100);
  } else if (kind === "stationary clamp") {
    pointer("pointerdown", 820, 400);
    viewport.style.minHeight = "1px";
    browser.height(-520);
    viewport.scrollTop = 0;
    viewport.style.minHeight = "";
    browser.height(80);
    fireEvent.scroll(viewport);
    pointer("pointerup", 820, 400);
  } else if (kind === "return thumb") {
    viewport.scrollTop = 0;
    fireEvent.scroll(viewport);
    pointer("pointerdown", 820, 20);
    viewport.scrollTop = 420;
    fireEvent.scroll(viewport);
    expect(reads).toHaveLength(0);
    viewport.scrollTop = 80;
    fireEvent.scroll(viewport);
    pointer("pointerup", 820, 60);
  } else if (kind === "tail growth") {
    fireEvent.keyDown(viewport, { key: "PageUp" });
    const measure = vi.mocked(HTMLElement.prototype.getBoundingClientRect).getMockImplementation()!;
    vi.mocked(HTMLElement.prototype.getBoundingClientRect).mockImplementation(function (this: HTMLElement) {
      const before = measure.call(this);
      if (this.dataset.messageKey === "message:1" && viewport.scrollTop === 220) browser.height(180);
      return before;
    });
    viewport.scrollTop = 220;
    fireEvent.scroll(viewport);
  } else if (kind === "resize") {
    fireEvent.keyDown(viewport, { key: "PageUp" });
    viewport.scrollTop = 352;
    fireEvent.scroll(viewport);
    browser.settle();
    expect(viewport.querySelector('[data-message-key="message:1"]')).not.toBeNull();
    expect(reads).toHaveLength(0);
    Object.defineProperty(viewport, "clientHeight", { value: 620, configurable: true });
    browser.reportExtent();
  } else if (kind === "clamp") {
    fireEvent.keyDown(viewport, { key: "PageUp" });
    browser.reportExtent(-520);
    viewport.scrollTop = 0;
    fireEvent.scroll(viewport);
  } else {
    viewport.scrollTop = 0;
    fireEvent.scroll(viewport);
    if (kind === "pen") {
      pointer("pointerdown", 30, 50);
      pointer("pointermove", 180, 51);
      pointer("pointermove", 180, 55);
    } else if (kind === "touch") {
      const point = (clientX: number, clientY: number) => ({ identifier: 1, clientX, clientY });
      fireEvent.touchStart(viewport, { touches: [point(30, 50)] });
      fireEvent.touchMove(viewport, { touches: [point(180, 51)] });
      fireEvent.touchMove(viewport, { touches: [point(180, 55)] });
    } else {
      fireEvent.wheel(viewport, { deltaY: -200, cancelable: true });
      act(() => {
        useSessionStore.setState({ connected: false });
        useSessionStore.setState({ connected: true });
        vi.advanceTimersByTime(1);
      });
    }
  }
  await act(async () => {});
  expect(reads).toHaveLength(kind.endsWith("thumb") || kind === "touch after layout" || kind === "layout before release" || kind === "tail growth" ? 1 : 0);
});

it.each(["temporary", "lasting"])("settles the half-screen threshold after a %s resize", async duration => {
  vi.useFakeTimers({ toFake: ["performance"] });
  install(5);
  useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
  const reads: number[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    const cursor = Number(new URL(input, "http://localhost").searchParams.get("before_seq"));
    if (!cursor) return Response.json({});
    reads.push(cursor);
    return Response.json({ messages: [{ role: "assistant", type: "thinking", seq: cursor - 1, body_state: "inline" }],
      oldest_loaded_seq: cursor - 1, has_more_messages: true });
  }));
  const browser = layout();
  browser.settle();
  const { viewport } = browser;
  fireEvent.wheel(viewport, { deltaY: -600 });
  viewport.scrollTop = 0;
  await act(async () => fireEvent.scroll(viewport));
  expect(reads).toEqual([5]);
  vi.advanceTimersByTime(200);
  browser.settle();
  await act(async () => {});
  expect(useSessionStore.getState().oldestSeq[session.id]).toBe(4);
  // No new visible rows. Measure a 302px body margin on either side
  // of the 300 -> 310px threshold change, with no change in extent.
  viewport.scrollTop = 352;
  const first = viewport.querySelector<HTMLElement>('[data-message-key="message:5"]')!;
  first.getBoundingClientRect = () => new DOMRect(0, viewport.getBoundingClientRect().top - 302, 800, 80);
  let height = 600;
  Object.defineProperty(viewport, "clientHeight", { get: () => height, configurable: true });
  browser.tick();
  height = 620;
  browser.tick();
  expect(reads).toEqual([5]);
  if (duration === "temporary") height = 600;
  browser.settle();
  expect(reads).toEqual(duration === "temporary" ? [5] : [5, 4]);
});

it("uses the explicit Home destination when mounting the loaded start changes the scroll range", async () => {
  useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    if (input.includes("before_seq=")) reads.push(input);
    return new Response(null, { status: 503 });
  }));
  const browser = layout();
  browser.settle();
  browser.deferScrollEvents(true);
  fireEvent.keyDown(browser.viewport, { key: "Home" });
  expect(browser.viewport.scrollTop).toBe(0);
  browser.height(180);
  await act(async () => fireEvent.scroll(browser.viewport));
  expect(reads).toHaveLength(1);
});

it.each([
  { label: "CSS zoom 2x triggers below half-screen in scroll units", zoom: 2, margin: 290, clientTop: 10, expectRead: true },
  { label: "CSS zoom 0.5x does not prematurely trigger above half-screen", zoom: 0.5, margin: 310, clientTop: 10, expectRead: false },
  { label: "browser zoom 1x adds border in scroll units", zoom: 1, margin: 295, clientTop: 10, expectRead: true },
])("converts top history margin to scroll units: $label", async ({ zoom, margin, clientTop, expectRead }) => {
  vi.useFakeTimers({ toFake: ["performance"] });
  useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
  const reads: number[] = [];
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    const cursor = Number(new URL(input, "http://localhost").searchParams.get("before_seq"));
    if (!cursor) return Response.json({});
    reads.push(cursor);
    return Response.json({ messages: [{ role: "assistant", type: "thinking", seq: cursor - 1, body_state: "inline" }],
      oldest_loaded_seq: cursor - 1, has_more_messages: true });
  }));
  const browser = layout();
  browser.settle();
  const { viewport } = browser;
  const previousRect = vi.mocked(HTMLElement.prototype.getBoundingClientRect).getMockImplementation()!;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    if (this.dataset.messageKey === "message:1") {
      return new DOMRect(0, viewport.getBoundingClientRect().top + clientTop * zoom - margin * zoom, 800, 80);
    }
    return previousRect.call(this);
  });
  Object.defineProperty(viewport, "currentCSSZoom", { get: () => zoom, configurable: true });
  Object.defineProperty(viewport, "clientTop", { get: () => clientTop, configurable: true });
  viewport.scrollTop = 600;
  fireEvent.wheel(viewport, { deltaY: -350, cancelable: true });
  viewport.scrollTop = 250;
  await act(async () => fireEvent.scroll(viewport));
  expect(reads).toEqual(expectRead ? [1] : []);
});

it.each(["untouched tap", "user moves after release"] as const)(
  "syncs expectedTop during alignPage pre-positioning (%s)", async (scenario) => {
    vi.useFakeTimers({ toFake: ["performance"] });
    applyTranscript(session.id, {
      messages: Array.from({ length: 15 }, (_, i) => ({
        role: "assistant", type: "text", seq: 20 + i, content: `Saved row ${i}`,
      })),
      oldest_loaded_seq: 20,
      next_message_seq: 35,
    });
    useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
    let finishPage!: (response: Response) => void;
    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      if (!input.includes("before_seq=")) return Response.json({});
      return new Promise<Response>((resolve) => { finishPage = resolve; });
    }));
    const browser = layout();
    browser.height(480);
    browser.settle();
    browser.reportExtent(480);
    const { viewport } = browser;
    let anchorTop = 0;
    const previousRect = vi.mocked(HTMLElement.prototype.getBoundingClientRect).getMockImplementation()!;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      if (this.dataset.messageKey === "message:20") {
        return new DOMRect(0, viewport.getBoundingClientRect().top + anchorTop, 800, 80);
      }
      return previousRect.call(this);
    });
    const expanded = document.createElement("div");
    expanded.className = "tool-header";
    expanded.setAttribute("aria-expanded", "true");
    viewport.append(expanded);
    fireEvent.wheel(viewport, { deltaY: -600, cancelable: true });
    viewport.scrollTop = 0;
    await act(async () => fireEvent.scroll(viewport));
    expect(finishPage).toBeTypeOf("function");

    const finger = { identifier: 9, clientX: 50, clientY: 200 };
    const originalQuery = viewport.querySelectorAll.bind(viewport);
    let hideAnchor = false;
    vi.spyOn(viewport, "querySelectorAll").mockImplementation((selector: string) => {
      const nodes = originalQuery(selector);
      if (hideAnchor && selector === "[data-message-key]") {
        return Array.from(nodes).filter((el) => (el as HTMLElement).dataset.messageKey !== "message:20") as unknown as NodeListOf<Element>;
      }
      return nodes;
    });
    const unsubscribe = useSessionStore.subscribe((state, prev) => {
      if (state.oldestSeq[session.id] === 10 && prev.oldestSeq[session.id] !== 10) {
        hideAnchor = true;
        const down = new MouseEvent("pointerdown", { bubbles: true, button: 0, clientX: 50, clientY: 200 });
        Object.defineProperties(down, { pointerId: { value: 9 }, pointerType: { value: "touch" }, isPrimary: { value: true } });
        fireEvent(viewport, down);
        fireEvent.touchStart(viewport, { touches: [finger] });
      }
    });
    try {
      const older = Array.from({ length: 10 }, (_, i) => ({
        role: "assistant", type: "text", seq: 10 + i, content: `Older row ${i}`,
      }));
      await act(async () => {
        finishPage(Response.json({ messages: older, oldest_loaded_seq: 10, has_more_messages: true }));
      });
      vi.advanceTimersByTime(200);
      browser.settle();
      await act(async () => {});
      expect(useSessionStore.getState().oldestSeq[session.id]).toBe(10);

      browser.deferScrollEvents(true);
      fireEvent.touchEnd(viewport, { touches: [], changedTouches: [finger] });
      const up = new MouseEvent("pointerup", { bubbles: true, button: 0, clientX: 50, clientY: 200 });
      Object.defineProperties(up, { pointerId: { value: 9 }, pointerType: { value: "touch" }, isPrimary: { value: true } });
      fireEvent(viewport, up);
      act(() => useSessionStore.setState({ subagents: { [session.id]: {} } }));
      const prePositionedTop = viewport.scrollTop;
      expect(prePositionedTop).toBeGreaterThan(0);

      hideAnchor = false;
      anchorTop = 20;
      if (scenario === "user moves after release") {
        viewport.scrollTop = prePositionedTop + 120;
        fireEvent.scroll(viewport);
        browser.tick();
        expect(viewport.scrollTop).toBe(prePositionedTop + 120);
      } else {
        browser.tick();
        expect(viewport.scrollTop).toBe(prePositionedTop + 20);
      }
    } finally {
      unsubscribe();
    }
  },
);

it.each(["forward", "backward"] as const)(
  "keeps start reading position while cross-message end row is unmounted and restores %s selection on remount",
  async (direction) => {
    vi.useFakeTimers({ toFake: ["performance"] });
    const rows: Message[] = Array.from({ length: 15 }, (_, i) => ({
      role: "assistant",
      type: "text",
      seq: 20 + i,
      content: `Saved row ${i}`,
    }));
    applyTranscript(session.id, { messages: rows, oldest_loaded_seq: 20, next_message_seq: 35 });
    useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
    let finishPage!: (response: Response) => void;
    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      if (!input.includes("before_seq=")) return Response.json({});
      return new Promise<Response>((resolve) => { finishPage = resolve; });
    }));
    const browser = layout();
    browser.settle();
    const { viewport } = browser;
    const previousRect = vi.mocked(HTMLElement.prototype.getBoundingClientRect).getMockImplementation()!;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      if (this.dataset.messageKey === "message:20") {
        return new DOMRect(0, viewport.getBoundingClientRect().top + 10, 800, 80);
      }
      if (this.dataset.messageKey === "message:21") {
        return new DOMRect(0, viewport.getBoundingClientRect().top + 90, 800, 80);
      }
      return previousRect.call(this);
    });
    vi.spyOn(Range.prototype, "getClientRects").mockImplementation(function (this: Range) {
      const container = this.startContainer instanceof Element ? this.startContainer : this.startContainer.parentElement;
      const row = container?.closest<HTMLElement>("[data-message-key]");
      const y = row?.dataset.messageKey === "message:20" ? 20 : 100;
      return [new DOMRect(0, y, 100, 20)] as unknown as DOMRectList;
    });

    fireEvent.wheel(viewport, { deltaY: -600, cancelable: true });
    viewport.scrollTop = 0;
    await act(async () => fireEvent.scroll(viewport));
    browser.settle();
    expect(finishPage).toBeTypeOf("function");

    const startRow = viewport.querySelector<HTMLElement>('[data-message-key="message:20"] .msg-content')!;
    const endRow = viewport.querySelector<HTMLElement>('[data-message-key="message:21"] .msg-content')!;
    const startText = document.createTreeWalker(startRow, NodeFilter.SHOW_TEXT).nextNode()!;
    const endText = document.createTreeWalker(endRow, NodeFilter.SHOW_TEXT).nextNode()!;
    const sel = document.getSelection()!;
    if (direction === "backward") sel.setBaseAndExtent(endText, 5, startText, 2);
    else sel.setBaseAndExtent(startText, 2, endText, 5);
    const expectedText = sel.toString();

    const originalQuery = viewport.querySelectorAll.bind(viewport);
    let hideEnd = true;
    vi.spyOn(viewport, "querySelectorAll").mockImplementation((selector: string) => {
      const nodes = originalQuery(selector);
      if (hideEnd && selector === "[data-message-key]") {
        return Array.from(nodes).filter((el) => (el as HTMLElement).dataset.messageKey !== "message:21") as unknown as NodeListOf<Element>;
      }
      return nodes;
    });

    await act(async () => {
      finishPage(Response.json({
        messages: [{ role: "assistant", type: "text", seq: 19, content: "Older row" }],
        oldest_loaded_seq: 19,
        has_more_messages: true,
      }));
    });
    vi.advanceTimersByTime(200);
    browser.tick();
    expect(browser.view.queryByText(/Automatic positioning did not finish/)).toBeNull();

    // Remount the end row before the positioning cycle finishes.
    hideEnd = false;
    browser.settle();
    const restored = document.getSelection()!;
    expect(restored.toString()).toBe(expectedText);
    const remountedStart = viewport.querySelector<HTMLElement>('[data-message-key="message:20"] .msg-content')!;
    const remountedEnd = viewport.querySelector<HTMLElement>('[data-message-key="message:21"] .msg-content')!;
    const newStartText = document.createTreeWalker(remountedStart, NodeFilter.SHOW_TEXT).nextNode()!;
    const newEndText = document.createTreeWalker(remountedEnd, NodeFilter.SHOW_TEXT).nextNode()!;
    if (direction === "backward") {
      expect(restored.anchorNode).toBe(newEndText);
      expect(restored.focusNode).toBe(newStartText);
    } else {
      expect(restored.anchorNode).toBe(newStartText);
      expect(restored.focusNode).toBe(newEndText);
    }
  },
);

it("abandons cross-message selection when end row stays unmounted or becomes fallback, and lets next page load", async () => {
  vi.useFakeTimers({ toFake: ["performance"] });
  const rows: Message[] = Array.from({ length: 15 }, (_, i) => ({
    role: "assistant",
    type: "text",
    seq: 20 + i,
    content: `Saved row ${i}`,
  }));
  applyTranscript(session.id, { messages: rows, oldest_loaded_seq: 20, next_message_seq: 35 });
  useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
  const requests: string[] = [];
  let finishFirst!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    if (!input.includes("before_seq=")) return Response.json({});
    requests.push(input);
    if (requests.length === 1) return new Promise<Response>((resolve) => { finishFirst = resolve; });
    return Response.json({
      messages: [{ role: "assistant", type: "text", seq: 18, content: "Even older" }],
      oldest_loaded_seq: 18,
      has_more_messages: false,
    });
  }));
  const browser = layout();
  browser.settle();
  const { viewport } = browser;
  const previousRect = vi.mocked(HTMLElement.prototype.getBoundingClientRect).getMockImplementation()!;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    if (this.dataset.messageKey === "message:20") return new DOMRect(0, viewport.getBoundingClientRect().top + 10, 800, 80);
    if (this.dataset.messageKey === "message:21") return new DOMRect(0, viewport.getBoundingClientRect().top + 90, 800, 80);
    return previousRect.call(this);
  });
  vi.spyOn(Range.prototype, "getClientRects").mockImplementation(() => [new DOMRect(0, 20, 100, 20)] as unknown as DOMRectList);

  fireEvent.wheel(viewport, { deltaY: -600, cancelable: true });
  viewport.scrollTop = 0;
  await act(async () => fireEvent.scroll(viewport));
  browser.settle();
  expect(finishFirst).toBeTypeOf("function");

  const startRow = viewport.querySelector<HTMLElement>('[data-message-key="message:20"] .msg-content')!;
  const endRow = viewport.querySelector<HTMLElement>('[data-message-key="message:21"] .msg-content')!;
  const startText = document.createTreeWalker(startRow, NodeFilter.SHOW_TEXT).nextNode()!;
  const endText = document.createTreeWalker(endRow, NodeFilter.SHOW_TEXT).nextNode()!;
  const sel = document.getSelection()!;
  sel.setBaseAndExtent(startText, 0, endText, 5);

  const originalQuery = viewport.querySelectorAll.bind(viewport);
  let hideEnd = true;
  vi.spyOn(viewport, "querySelectorAll").mockImplementation((selector: string) => {
    const nodes = originalQuery(selector);
    if (hideEnd && selector === "[data-message-key]") {
      return Array.from(nodes).filter((el) => (el as HTMLElement).dataset.messageKey !== "message:21") as unknown as NodeListOf<Element>;
    }
    return nodes;
  });

  await act(async () => {
    finishFirst(Response.json({
      messages: [{ role: "assistant", type: "text", seq: 19, content: "Older row" }],
      oldest_loaded_seq: 19,
      has_more_messages: true,
    }));
  });
  vi.advanceTimersByTime(200);
  browser.settle();
  await act(async () => {});
  expect(useSessionStore.getState().oldestSeq[session.id]).toBe(19);
  expect(requests).toHaveLength(1);

  // Remounting after positioning finished must not resurrect the selection.
  sel.removeAllRanges();
  hideEnd = false;
  browser.settle();
  expect(document.getSelection()?.rangeCount ?? 0).toBe(0);

  // Next history page can load normally (either automatically via continuation
  // or via the manual button once the previous read has settled).
  await act(async () => {});
  if (requests.length === 1) {
    expect(browser.view.getByRole("button", { name: "Load earlier messages" })).toBeEnabled();
    await act(async () => fireEvent.click(browser.view.getByRole("button", { name: "Load earlier messages" })));
  }
  vi.advanceTimersByTime(200);
  browser.settle();
  await act(async () => {});
  expect(requests).toHaveLength(2);
  expect(useSessionStore.getState().oldestSeq[session.id]).toBe(18);
});

it("abandons cross-message selection when user clears selection or end row renders error fallback", async () => {
  vi.useFakeTimers({ toFake: ["performance"] });
  const rows: Message[] = Array.from({ length: 15 }, (_, i) => ({
    role: "assistant",
    type: "text",
    seq: 20 + i,
    content: `Saved row ${i}`,
  }));
  applyTranscript(session.id, { messages: rows, oldest_loaded_seq: 20, next_message_seq: 35 });
  useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
  let finishPage!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn(async (input: string) => {
    if (!input.includes("before_seq=")) return Response.json({});
    return new Promise<Response>((resolve) => { finishPage = resolve; });
  }));
  const browser = layout();
  browser.settle();
  const { viewport } = browser;
  const previousRect = vi.mocked(HTMLElement.prototype.getBoundingClientRect).getMockImplementation()!;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    if (this.dataset.messageKey === "message:20") return new DOMRect(0, viewport.getBoundingClientRect().top + 10, 800, 80);
    if (this.dataset.messageKey === "message:21") return new DOMRect(0, viewport.getBoundingClientRect().top + 90, 800, 80);
    return previousRect.call(this);
  });
  vi.spyOn(Range.prototype, "getClientRects").mockImplementation(() => [new DOMRect(0, 20, 100, 20)] as unknown as DOMRectList);

  fireEvent.wheel(viewport, { deltaY: -600, cancelable: true });
  viewport.scrollTop = 0;
  await act(async () => fireEvent.scroll(viewport));
  browser.settle();

  const startRow = viewport.querySelector<HTMLElement>('[data-message-key="message:20"] .msg-content')!;
  const endRow = viewport.querySelector<HTMLElement>('[data-message-key="message:21"] .msg-content')!;
  const startText = document.createTreeWalker(startRow, NodeFilter.SHOW_TEXT).nextNode()!;
  const endText = document.createTreeWalker(endRow, NodeFilter.SHOW_TEXT).nextNode()!;
  const sel = document.getSelection()!;
  sel.setBaseAndExtent(startText, 0, endText, 5);

  // Replace end row body to mimic ChatErrorBoundary fallback card.
  endRow.className = "";
  endRow.textContent = "This message could not be displayed.";
  await act(async () => {
    finishPage(Response.json({
      messages: [{ role: "assistant", type: "text", seq: 19, content: "Older row" }],
      oldest_loaded_seq: 19,
      has_more_messages: true,
    }));
  });
  vi.advanceTimersByTime(200);
  sel.removeAllRanges();
  document.dispatchEvent(new Event("selectionchange"));
  browser.settle();
  expect(document.getSelection()?.rangeCount ?? 0).toBe(0);
});

it.each(["scroll", "switch", "unmount"] as const)(
  "disposes pending fonts.ready callback after %s without moving viewport",
  async (event) => {
    vi.useFakeTimers({ toFake: ["performance"] });
    let resolveFonts!: () => void;
    const ready = new Promise<FontFaceSet>((resolve) => {
      resolveFonts = () => resolve(document.fonts);
    });
    let status: FontFaceSetLoadStatus = "loading";
    Object.defineProperty(document, "fonts", {
      configurable: true,
      value: {
        get status() { return status; },
        ready,
        add: vi.fn(),
      },
    });
    useSessionStore.setState({ token: "position-test", connected: true, hasMoreMessages: { [session.id]: true } });
    let finishPage!: (response: Response) => void;
    vi.stubGlobal("fetch", vi.fn(async (input: string) => {
      if (!input.includes("before_seq=")) return Response.json({});
      return new Promise<Response>((resolve) => { finishPage = resolve; });
    }));
    const browser = layout();
    browser.settle();
    const { viewport } = browser;
    const previousRect = vi.mocked(HTMLElement.prototype.getBoundingClientRect).getMockImplementation()!;
    let rowTop = 10;
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      if (this.dataset.messageKey === "message:1") {
        return new DOMRect(0, viewport.getBoundingClientRect().top + rowTop, 800, 80);
      }
      return previousRect.call(this);
    });
    vi.spyOn(Range.prototype, "getClientRects").mockImplementation(() => [new DOMRect(0, rowTop, 100, 20)] as unknown as DOMRectList);

    fireEvent.wheel(viewport, { deltaY: -600, cancelable: true });
    viewport.scrollTop = 0;
    await act(async () => fireEvent.scroll(viewport));
    browser.settle();

    const startRow = viewport.querySelector<HTMLElement>('[data-message-key="message:1"] .msg-content')!;
    const startText = document.createTreeWalker(startRow, NodeFilter.SHOW_TEXT).nextNode()!;
    document.getSelection()!.setBaseAndExtent(startText, 0, startText, 5);

    await act(async () => {
      finishPage(Response.json({
        messages: [{ role: "assistant", type: "text", seq: 0, content: "Older row" }],
        oldest_loaded_seq: 0,
        has_more_messages: false,
      }));
    });
    vi.advanceTimersByTime(200);
    browser.settle();

    if (event === "scroll") {
      viewport.scrollTop = 250;
      fireEvent.scroll(viewport);
    } else if (event === "switch") {
      act(() => useSessionStore.setState({ activeSessionId: "other-session" }));
    } else {
      browser.view.unmount();
    }
    const writesBefore = browser.writes.length;
    const topBefore = viewport.scrollTop;
    rowTop = 120;
    status = "loaded";
    await act(async () => {
      resolveFonts();
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(browser.writes.length).toBe(writesBefore);
    expect(viewport.scrollTop).toBe(topBefore);
  },
);
