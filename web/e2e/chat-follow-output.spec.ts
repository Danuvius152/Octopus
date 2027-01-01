import { writeFile } from "node:fs/promises";
import { antigravityCatalogFixture, backendCatalogFixture } from "../src/test-support/backendCatalog";
import { deferred } from "../src/test-support/deferred";
import projections from "../src/lib/browserProjectionReplay.json" with { type: "json" };
import { expect, type Page, type WebSocketRoute } from "./test";
import { isEmptyChatCollection, mockChatGet, mockChatHttp, mockChatTest as test, mockChatSocket, type MockSubmission } from "./mock-chat";
import { enterAccountCredentials } from "./current-account";
import type { Message, PendingQuestion } from "../src/stores/sessionStore";
import type { MessageInput } from "../src/lib/turnOutcome";
import type { RuntimeMetadata } from "../src/api";
import type { Locator, Route } from "@playwright/test";
import { capturePaint } from "./paint-capture";

// Chromium headless hides native scrollbars by default. A real thumb drag
// needs the actual scrollbar, rather than an empty CSS-reserved gutter.
test.use({ launchOptions: { ignoreDefaultArgs: ["--hide-scrollbars"] } });
test.describe.configure({ mode: "parallel" });

const identity = (thread: string, item: string): RuntimeMetadata => ({ request_id: "request", attempt_id: "attempt", native: {
  thread_id: thread, turn_id: "turn", item_id: item, root_thread_id: "root", root_turn_id: "turn",
} });
const helper = { card_id: "helper-card", task_id: "helper", native_thread_id: "helper", native_turn_id: "turn",
  runtime_metadata: identity("helper", "item"), status: "running", name: "Helper", description: "Reading", prompt: "", summary: "", steps: [] };

// Stable behavior is observed across the original window of real browser frames.
const observationFrames = 24;

async function observeFrames(scroller: Locator) {
  await scroller.evaluate(async (_viewport, frames) => {
    for (let frame = 0; frame < frames; frame++) {
      await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
    }
  }, observationFrames);
}

async function observeTail(scroller: Locator, frames = observationFrames) {
  const maximumGap = await scroller.evaluate(async (viewport, frames) => {
    let maximum = 0;
    for (let frame = 0; frame < frames; frame++) {
      await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
      maximum = Math.max(maximum, viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop);
    }
    return maximum;
  }, frames);
  expect(maximumGap, "the transcript stays at the tail throughout the observation").toBeLessThanOrEqual(2);
}

async function observeScrollPosition(scroller: Locator, top: number, tolerance = 2) {
  const drift = await scroller.evaluate(async (viewport, { top, frames }) => {
    let maximum = 0;
    for (let frame = 0; frame < frames; frame++) {
      await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
      maximum = Math.max(maximum, Math.abs(viewport.scrollTop - top));
    }
    return maximum;
  }, { top, frames: observationFrames });
  expect(drift, "the reading position stays parked throughout the observation").toBeLessThanOrEqual(tolerance);
}

async function trackTop(locator: Locator) {
  return locator.evaluateHandle((element) => {
    const top = element.getBoundingClientRect().top;
    let maximum = 0;
    let frame = 0;
    const sample = () => {
      maximum = element.isConnected ? Math.max(maximum, Math.abs(element.getBoundingClientRect().top - top)) : Infinity;
      frame = requestAnimationFrame(sample);
    };
    frame = requestAnimationFrame(sample);
    return { stop: () => { cancelAnimationFrame(frame); return maximum; } };
  });
}

function trackScrollEnd(scroller: Locator) {
  return scroller.evaluateHandle((viewport) => {
    let top = viewport.scrollTop;
    const ended = () => { top = viewport.scrollTop; };
    viewport.addEventListener("scrollend", ended);
    return {
      settledTop: () => top === viewport.scrollTop ? top : null,
      stop: () => viewport.removeEventListener("scrollend", ended),
    };
  });
}

async function scrollUpWithWheel(page: Page, scroller: Locator, distance: number) {
  await scroller.hover();
  const from = await scroller.evaluate((viewport) => viewport.scrollTop);
  const scroll = await trackScrollEnd(scroller);
  try {
    await page.mouse.wheel(0, -distance);
    await expect.poll(() => scroll.evaluate((event) => event.settledTop() ?? Infinity)).toBeLessThan(from);
  } finally {
    await scroll.evaluate((event) => event.stop());
    await scroll.dispose();
  }
}

function scrollbarThumb(element: Element) {
  const viewport = element as HTMLElement;
  const box = viewport.getBoundingClientRect();
  const gutter = viewport.offsetWidth - viewport.clientWidth;
  const height = viewport.clientHeight ** 2 / viewport.scrollHeight;
  return { x: box.right - Math.max(2, gutter / 2),
    y: box.top + viewport.clientHeight * viewport.scrollTop / viewport.scrollHeight + height / 2, gutter };
}

async function expectFooterMarkerInViewport(scroller: Locator) {
  // Streaming text is deliberately plain. Measure its final text range rather
  // than looking for a Markdown heading or accepting a tall ancestor's overlap.
  await expect.poll(() => scroller.evaluate((viewport) => {
    const text = viewport.querySelector(".msg-streaming-text")?.firstChild;
    const marker = "Static Footer final marker";
    const index = text?.textContent?.lastIndexOf(marker) ?? -1;
    if (!text || index < 0) return false;
    const range = document.createRange();
    range.setStart(text, index); range.setEnd(text, index + marker.length);
    const bounds = range.getBoundingClientRect();
    const visible = viewport.getBoundingClientRect();
    return bounds.height > 0 && bounds.top >= visible.top && bounds.bottom <= visible.bottom + 1;
  })).toBe(true);
}

function holdAnimationFrames(page: Page) {
  return page.evaluateHandle(() => {
    const request = window.requestAnimationFrame, cancel = window.cancelAnimationFrame;
    let serial = 0;
    const pending = new Map<number, FrameRequestCallback>();
    window.requestAnimationFrame = (callback) => { const id = --serial; pending.set(id, callback); return id; };
    window.cancelAnimationFrame = (id) => { if (id < 0) pending.delete(id); else cancel(id); };
    const flush = (at?: number) => {
      const batch = [...pending.values()]; pending.clear();
      for (const callback of batch) callback(at ?? performance.now());
    };
    const release = () => {
      window.requestAnimationFrame = request; window.cancelAnimationFrame = cancel;
      for (const callback of pending.values()) request(callback);
      pending.clear();
    };
    const releaseWhenDrained = (frameLimit: number) => new Promise<boolean>((resolve, reject) => {
      let delivered = 0;
      const advance = (at: number) => {
        try {
          flush(at);
        } catch (error) {
          release();
          reject(error);
          return;
        }
        delivered++;
        if (pending.size === 0) {
          release();
          resolve(true);
        } else if (delivered === frameLimit) resolve(false);
        else request(advance);
      };
      request(advance);
    });
    return { count: () => pending.size, flush, release, releaseWhenDrained };
  });
}

async function revealWithHeldFrames(scroller: Locator, gate: Awaited<ReturnType<typeof holdAnimationFrames>>) {
  for (let frame = 0; frame < 24; frame++) {
    await gate.evaluate((queued) => queued.flush());
    if (await scroller.evaluate((element) => getComputedStyle(element).visibility === "visible")) return true;
  }
  return false;
}

function controlledTouch(scroller: Locator) {
  return scroller.evaluateHandle((viewport) => ({
    viewport,
    emit(type: "touchstart" | "touchmove" | "touchend", clientY: number) {
      const point = new Touch({ identifier: 71, target: viewport, clientX: 400, clientY });
      viewport.dispatchEvent(new TouchEvent(type, { bubbles: true,
        touches: type === "touchend" ? [] : [point], changedTouches: [point] }));
    },
  }));
}

function holdNativeScroll(scroller: Locator) {
  return scroller.evaluateHandle((viewport) => {
    const suppress = (event: Event) => {
      if (event.target === viewport && event.isTrusted) event.stopImmediatePropagation();
    };
    document.addEventListener("scroll", suppress, true);
    return { release: () => document.removeEventListener("scroll", suppress, true) };
  });
}

interface ChatSnapshot {
  messages: MessageInput[];
  root_text_preview?: { content: string; root_text: NonNullable<Message["root_text"]> };
  active_attempt?: { request_id: string; attempt_id: string } | null;
  next_message_seq: number;
  oldest_loaded_seq: number | null;
  has_more_messages: boolean;
}

function dispatchFor(snapshot: ChatSnapshot) {
  const active = snapshot.active_attempt === undefined ? { request_id: "request", attempt_id: "attempt" } : snapshot.active_attempt;
  return { status: active ? "running" : "idle", active_attempt: active, dispatch_state: {
    generation: "follow-service", revision: snapshot.active_attempt === undefined ? 1 : snapshot.next_message_seq,
    paused: false, active_request_id: active?.request_id ?? null, active_operation: active ? "message" : null, items: [],
  } };
}

interface OpenChatOptions {
  beforeDetail?: () => Promise<void>;
  backend?: "codex" | "antigravity-cli" | "claude-code";
  beforeSelect?: () => Promise<void>;
  content?: (index: number) => string;
  submit?: (message: MockSubmission) => void;
}

async function openChat(page: Page, history: number | ChatSnapshot = 40, pending: PendingQuestion[] = [],
  { beforeSelect, beforeDetail, content = (index) => `Saved row ${index + 1}`, submit, backend = "codex" }: OpenChatOptions = {}) {
  const session = { id: "follow-output", agent_id: "follow-agent", name: "Following output", backend,
    status: "running", archived: false, working_dir: "/tmp", created_at: "2026-11-12T00:00:00Z" };
  const count = typeof history === "number" ? history : history.messages.length;
  let snapshot: ChatSnapshot = typeof history === "number" ? {
    messages: Array.from({ length: count }, (_, index) => ({
      role: "assistant", type: "text", seq: index + 1, content: content(index),
    })),
    next_message_seq: count ? count + 1 : 0, oldest_loaded_seq: count ? 1 : null, has_more_messages: false,
  } : history;
  let socket!: WebSocketRoute;
  await mockChatHttp(page, (url) => url.pathname.startsWith("/api/"), async (route) => {
    const request = route.request();
    const path = new URL(request.url()).pathname;
    let data: unknown;
    if (request.method() === "POST" && path === "/api/auth/login") data = { token: "follow-token" };
    else if (request.method() !== "GET") return route.fallback();
    else if (path === "/api/auth/state") data = { accounts_exist: true };
    else if (path === "/api/auth/identity") data = { user_id: "follow-user", label: "Reader", is_admin: false };
    else if (path === "/api/agents") data = [{ id: session.agent_id, name: "Octo", backend, pinned: true, is_system: true }];
    else if (path === "/api/backends") data = backend === "antigravity-cli"
      ? { ...antigravityCatalogFixture(), available: [backend], default: backend } : backendCatalogFixture([backend], backend);
    else if (backend === "antigravity-cli" && path === "/api/backends/antigravity-cli/models")
      data = { models: [], reasoning_efforts: [], service_tiers: [] };
    else if (path === "/api/sessions") data = [{ ...session, status: dispatchFor(snapshot).status }];
    else if (isEmptyChatCollection(path, [session.id])) data = [];
    else if (path === `/api/sessions/${session.id}/submissions`) data = { items: [], next_cursor: null };
    else if (path === `/api/sessions/${session.id}`) data = { ...session,
      ...snapshot, ...dispatchFor(snapshot), pending_questions: pending, subagents: [],
    };
    if (path === `/api/sessions/${session.id}`) await beforeDetail?.();
    return data === undefined ? route.fallback() : route.fulfill({ json: data });
  });
  await mockChatSocket(page, "follow-token", (ws) => { socket = ws; }, submit && { session, receive: submit });
  await page.goto("/");
  await enterAccountCredentials(page, { username: "reader", password: "mock-password" });
  if (await page.evaluate(() => window.matchMedia("(max-width: 768px)").matches)) {
    await page.getByRole("button", { name: "Toggle sidebar", exact: true }).click();
  }
  await page.locator(".agent-item", { hasText: "Octo" }).click();
  await beforeSelect?.();
  await page.locator(".session-item", { hasText: session.name }).click();
  await expect(page.locator(".conn-status.on")).toBeVisible();
  const scroller = page.locator(".chat-messages");
  const gap = () => scroller.evaluate((element) => element.scrollHeight - element.clientHeight - element.scrollTop);
  if (!beforeSelect && typeof history === "number") {
    await expect(scroller.getByText(`Saved row ${count}`, { exact: true })).toBeVisible();
    await expect.poll(gap).toBeLessThanOrEqual(2);
  }
  const send = (event: Record<string, unknown>) => socket.send(JSON.stringify({ ...event, session_id: session.id }));
  const output = (label: string) => Array.from({ length: 12 }, (_, index) => `${label} line ${index + 1}`).join("\n") + "\n";
  const replaceOnReconnect = (next: typeof snapshot) => {
    snapshot = next;
    socket.close({ code: 1012, reason: "Read a replacement transcript window" });
  };
  return { scroller, gap, send, output, session, replaceOnReconnect, updateSnapshot: (next: ChatSnapshot) => { snapshot = next; } };
}

const acpAttempt = { request_id: "request", attempt_id: "attempt" };
const acpRoot = { kind: "acp" as const, session_id: "parent", root_session_id: "parent", input_group_id: "input" };
const acpMetadata: RuntimeMetadata = { ...acpAttempt, record: { version: 1, source: acpRoot } };
function rootPart(content: string, block_seq: number, start = 0, missing = 0) {
  const prefix_bytes = Buffer.byteLength(content);
  return { content: content + (missing ? "…" : ""), root_text: { ...acpAttempt, block_seq,
    start, end: start + prefix_bytes + missing, prefix_bytes, truncated: !!missing } };
}
function rootRow(seq: number, part: ReturnType<typeof rootPart>): Message {
  return { role: "assistant", type: "text", seq, ...part, tool_input: { root_block_seq: part.root_text.block_seq },
    runtime_metadata: { ...acpAttempt, record: { version: 1, source: acpRoot, text_purpose: "progress" } },
    body_state: part.root_text.truncated ? "preview" : "inline",
    detail_ref: part.root_text.truncated ? `/api/sessions/follow-output/messages/${seq}` : null };
}
const rootFrame = (part: ReturnType<typeof rootPart>) =>
  ({ ...acpAttempt, type: "assistant_delta", runtime_metadata: acpMetadata, ...part });

test("AGY root restores on reload and return, reads one gap and keeps the longer prefix until manual expansion", async ({ page }) => {
  const base = { messages: [], next_message_seq: 0, oldest_loaded_seq: null, has_more_messages: false };
  const initial = { ...base, root_text_preview: rootPart("中🎋", 0) };
  let details = 0, exact = 0;
  page.on("request", request => {
    if (request.url().endsWith("/api/sessions/follow-output?view=browser")) details++;
  });
  const { scroller, session, send, updateSnapshot, replaceOnReconnect } = await openChat(page, initial, [], { backend: "antigravity-cli" });
  const live = scroller.locator(".msg-streaming-text");
  const reopen = async () => {
    await page.reload();
    await page.locator(".agent-item", { hasText: "Octo" }).click();
    await page.locator(".session-item", { hasText: session.name }).click();
  };
  await expect(live).toHaveText("中🎋");
  await reopen();
  await expect(live).toHaveText("中🎋");
  await page.getByRole("button", { name: /^Schedules/ }).click();
  await expect(scroller).toBeHidden();
  updateSnapshot({ ...base, root_text_preview: rootPart("中🎋中🎋", 0) });
  await page.locator(".session-item", { hasText: session.name }).click();
  await expect(live).toHaveText("中🎋中🎋");
  const beforeGap = details;
  const missing = rootFrame(rootPart("尾", 0, 17));
  updateSnapshot({ ...base, root_text_preview: rootPart("中🎋中🎋…", 0, 0, 3) });
  send(missing);
  send(missing);
  await expect(live).toHaveText("中🎋中🎋……");
  expect(details - beforeGap).toBe(1);
  const full = "中🎋中🎋…尾声";
  const row = rootRow(0, rootPart("中🎋", 0, 0, Buffer.byteLength(full) - 7));
  await mockChatGet(page, row.detail_ref + "?view=browser", async route => {
    exact++;
    await route.fulfill({ json: { role: row.role, type: row.type, seq: row.seq, content: full,
      runtime_metadata: row.runtime_metadata, tool_input: row.tool_input } });
  });
  send({ ...row, ...acpAttempt, type: "assistant_text" });
  await expect(live).toHaveCount(0);
  await expect(scroller.getByText("中🎋中🎋……", { exact: true })).toBeVisible();
  expect(exact).toBe(0);
  await scroller.getByRole("button", { name: "View full message" }).click();
  await expect(scroller.getByText(full, { exact: true })).toBeVisible();
  const committed = { ...base, messages: [row], next_message_seq: 1, oldest_loaded_seq: 0 };
  replaceOnReconnect(committed);
  await expect.poll(() => details).toBe(beforeGap + 2);
  await expect(page.locator(".conn-status.on")).toBeVisible();
  await expect(scroller.getByText(full, { exact: true })).toBeVisible();
  await reopen();
  await expect(scroller.getByText("中🎋…", { exact: true })).toBeVisible();
  expect(exact).toBe(1);
  await expect(scroller.getByRole("button", { name: "View full message" })).toBeVisible();
});

test("AGY root keeps one readable row when a saved block exceeds the identity budget", async ({ page }) => {
  const { scroller, send, replaceOnReconnect } = await openChat(page, {
    messages: [], next_message_seq: 0, oldest_loaded_seq: null, has_more_messages: false,
    root_text_preview: rootPart("Verified ", 0),
  }, [], { backend: "antigravity-cli" });
  const prefix = "Verified 中🎋";
  const detail_ref = "/api/sessions/follow-output/messages/0";
  const root_text = rootPart("", 0, 0, Buffer.byteLength(prefix)).root_text;
  const props = { seq: 0, detail_ref, identity_unavailable: true, root_text };
  const row: Message = { ...props, type: "notice", role: "assistant", body_state: "preview", content: "Unavailable" };
  let reads = 0;
  await mockChatGet(page, detail_ref + "?view=browser", async route => {
    reads++;
    const full = rootRow(0, rootPart(prefix, 0));
    await route.fulfill({ json: { seq: 0, role: "assistant", type: "text", content: prefix,
      runtime_metadata: full.runtime_metadata, tool_input: full.tool_input } });
  });
  const live = scroller.locator(".msg-streaming-text");
  await expect(live).toHaveText("Verified");
  send(rootFrame(rootPart(prefix, 0)));
  await expect(live).toHaveText(prefix);
  send({ ...props, type: "browser_unavailable", message: "Unavailable" });
  await expect(live).toHaveCount(0);
  await expect(scroller.getByText(prefix, { exact: true })).toHaveCount(1);
  await expect(scroller.getByText("Unavailable")).toHaveCount(0);
  expect(reads).toBe(0);
  await scroller.getByRole("button", { name: "View full message" }).click();
  await expect(scroller.getByRole("button", { name: "Show preview" })).toBeVisible();
  await expect(scroller.getByText(prefix, { exact: true })).toHaveCount(1);
  const reloaded = page.waitForResponse(response => response.url().endsWith("/follow-output?view=browser"));
  replaceOnReconnect({ messages: [row], next_message_seq: 1, oldest_loaded_seq: 0, has_more_messages: false });
  await reloaded;
  await expect(page.locator(".conn-status.on")).toBeVisible();
  await expect(scroller.getByText(prefix, { exact: true })).toHaveCount(1);
  await expect(scroller.getByRole("button", { name: "Show preview" })).toBeVisible();
  expect(reads).toBe(1);
});

test("AGY root keeps Refresh history after a late snapshot until the missing row is installed", async ({ page }) => {
  const first = rootRow(0, rootPart("First", 0));
  const second = rootRow(1, rootPart("Second", 1));
  const base = { messages: [first], next_message_seq: 1, oldest_loaded_seq: 0, has_more_messages: false };
  const missing = { ...base, root_text_commit: { ...acpAttempt, block_seq: 1, committed_seq: 1 }, root_text_recheck: true };
  const { scroller, updateSnapshot } = await openChat(page, missing, [], { backend: "antigravity-cli" });
  const retry = page.getByRole("button", { name: "Refresh history" });
  await expect(retry).toBeVisible();
  const requests: Route[] = [];
  await mockChatGet(page, "/api/sessions/follow-output?view=browser", async route => { requests.push(route); });
  await retry.click();
  await retry.click();
  await expect.poll(() => requests.length).toBe(2);
  await requests[1].fulfill({ json: { id: "follow-output", ...missing, ...dispatchFor(missing) } });
  await requests[0].fulfill({ json: { id: "follow-output", ...base, ...dispatchFor(base) } });
  await observeFrames(scroller);
  await expect(retry).toBeVisible();
  const saved = { ...base, messages: [first, second], next_message_seq: 2 };
  updateSnapshot(saved);
  await retry.click();
  await expect.poll(() => requests.length).toBe(3);
  await requests[2].fallback();
  await expect(scroller.getByText("Second", { exact: true })).toBeVisible();
  await expect(retry).toHaveCount(0);
});

function rootHistory(): Message[] {
  return Array.from({ length: 4 }, (_, index) => ({
    role: "assistant", type: "text", seq: index + 1, content: `Saved row ${index + 1}`,
  }));
}

for (const { kind, wsFirst } of ["saved", "degraded"].flatMap(kind => [{ kind, wsFirst: false }, { kind, wsFirst: true }])) {
  const scenario = wsFirst ? `keeps the ${kind} prefix when WS starts a retry before the reconnect GET`
    : `transfers the prefix and selection to a ${kind} row when reconnect starts a retry`;
  test(`AGY root ${scenario}`, async ({ page }) => {
    const { scroller, send, replaceOnReconnect } = await openChat(page, 4, [], { backend: "antigravity-cli" });
    const prefix = "Verified first 中🎋";
    const full = prefix + "尾";
    const live = scroller.locator(".msg-streaming-text");
    send(rootFrame(rootPart(prefix, 0)));
    await expect(live).toHaveText(prefix);
    await expect(live).toBeInViewport({ ratio: 1 });
    if (!wsFirst) await selectLiveWords(live, /Verified first/);

    const row = rootRow(5, rootPart("Verified", 0, 0, Buffer.byteLength(full) - 8));
    const saved: Message = kind === "saved" ? row : {
      seq: 5, role: "assistant", type: "notice", body_state: "preview", content: "Unavailable",
      root_text: { ...row.root_text!, prefix_bytes: 0 }, identity_unavailable: true, detail_ref: row.detail_ref,
    };
    let reads = 0;
    await mockChatGet(page, row.detail_ref + "?view=browser", async route => {
      reads++;
      await route.fulfill({ json: { role: row.role, type: row.type, seq: row.seq, content: full,
        runtime_metadata: row.runtime_metadata, tool_input: row.tool_input } });
    });
    const retry = { ...acpAttempt, attempt_id: "retry" };
    const next = rootPart("Retry output", 0);
    const history = { messages: [...rootHistory(), saved], next_message_seq: 6, oldest_loaded_seq: 1, has_more_messages: false };
    const requests: Route[] = [];
    if (wsFirst) {
      await mockChatGet(page, "/api/sessions/follow-output?view=browser", async route => {
        requests.push(route);
        if (requests.length > 1) await route.fallback();
      });
      // The confirmation has no preview. Only the new socket can supply retry output.
      replaceOnReconnect({ ...history, active_attempt: retry });
      await expect.poll(() => requests.length).toBe(1);
      send({ type: "attempt_started", ...retry });
      send({ ...rootFrame(next), ...retry, runtime_metadata: { ...acpMetadata, ...retry },
        root_text: { ...next.root_text, ...retry } });
      await expect(live).toHaveText(next.content);
      await requests[0].fulfill({ json: { id: "follow-output", ...history, ...dispatchFor(history) } });
      await expect.poll(() => requests.length).toBe(2);
    } else {
      replaceOnReconnect({ ...history, active_attempt: retry, root_text_preview: { ...next, root_text: { ...next.root_text, ...retry } } });
    }
    await expect(live).toHaveText(next.content);
    const prior = scroller.locator('[data-message-key="message:5"]');
    await expect(prior.getByText(prefix + "…", { exact: true })).toBeVisible();
    await expect(scroller.getByText(/Verified first/)).toHaveCount(1);
    if (!wsFirst) {
      await expect.poll(() => prior.evaluate(element => {
        const selection = window.getSelection();
        return selection && element.contains(selection.anchorNode) ? selection.toString() : "";
      })).toBe("Verified first");
    }
    await expect(page.getByRole("button", { name: "Jump to latest", exact: true })).toHaveCount(0);
    expect(reads).toBe(0);
    await prior.getByRole("button", { name: "View full message" }).click();
    await expect(prior.getByText(full, { exact: true })).toBeVisible();
    await expect(live).toHaveText(next.content);
    expect(reads).toBe(1);
    if (wsFirst) expect(requests).toHaveLength(2);
  });
}

test("AGY root transfers the selection to the same block when reconnect brings two identical rows", async ({ page }) => {
  const prefix = rootHistory();
  const first = rootRow(5, rootPart("Same text twice", 0));
  const second = rootRow(6, rootPart("Same text twice", 1));
  const { scroller, send, replaceOnReconnect } = await openChat(page, {
    messages: prefix, next_message_seq: 5, oldest_loaded_seq: 1, has_more_messages: false,
    root_text_preview: rootPart("Same text ", 1),
  }, [], { backend: "antigravity-cli" });
  const live = scroller.locator(".msg-streaming-text");
  await expect(live).toHaveText("Same text");
  send(rootFrame(rootPart("twice", 1, 10)));
  send(rootFrame(rootPart("twice", 1, 10)));
  await expect(live).toHaveText("Same text twice");
  await expect(live).toBeInViewport({ ratio: 1 });
  await selectLiveWords(live, /text twice/);
  replaceOnReconnect({ messages: [...prefix, first, second], next_message_seq: 7, oldest_loaded_seq: 1, has_more_messages: false });
  await expect(scroller.getByText("Same text twice", { exact: true })).toHaveCount(2);
  await expect(live).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => window.getSelection()?.anchorNode?.parentElement
    ?.closest("[data-message-key]")?.getAttribute("data-message-key"))).toBe("message:6");
  expect(await page.evaluate(() => window.getSelection()?.toString())).toBe("text twice");
  await expect(page.getByRole("button", { name: "Jump to latest", exact: true })).toHaveCount(0);
});

async function mockHistoryPages(page: Page) {
  const pages: Route[] = [];
  await mockChatHttp(page, (url) => url.pathname === "/api/sessions/follow-output/messages" &&
    /^\?before_seq=\d+&view=browser$/.test(url.search), async (route) => {
    if (route.request().method() !== "GET") return route.fallback();
    pages.push(route);
  });
  return pages;
}

function mockHelperDetails(page: Page, seq: number) {
  return mockChatGet(page, `/api/sessions/follow-output/native-details/${seq}?view=browser`, (route) => route.fulfill({ json: {
    anchor_seq: seq, child: helper, availability: "not_collected", messages: [], next_after_seq: null, has_more: false,
  } }));
}

const snoozedQuestionEvent = (seq: number): Message => ({ role: "system", type: "question_snoozed", seq,
  tool_use_id: `optional-question-${seq}`, content: "Automatic question expiry paused while you answer.",
  tool_input: { deadline: null, snoozed: true } });

test("hidden question events leave history readable on first reveal, paging and reconnect", async ({ page }) => {
  const row = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `Saved row ${seq}` });
  const messages = Array.from({ length: 60 }, (_, index) => {
    const seq = index + 100;
    return seq === 100 || seq === 138 || seq >= 140 ? snoozedQuestionEvent(seq) : row(seq);
  });
  let gate!: Awaited<ReturnType<typeof holdAnimationFrames>>;
  const pages = await mockHistoryPages(page);
  const { scroller, replaceOnReconnect } = await openChat(page, {
    messages, next_message_seq: 160, oldest_loaded_seq: 100, has_more_messages: true,
  }, [], { beforeSelect: async () => { gate = await holdAnimationFrames(page); } });
  try {
    await expect(scroller).toBeAttached();
    expect(await scroller.evaluate((element) => getComputedStyle(element).visibility)).toBe("hidden");
    expect(await revealWithHeldFrames(scroller, gate)).toBe(true);
    await expect(scroller.getByText("Saved row 139", { exact: true })).toBeInViewport({ ratio: 1 });
    await expect(scroller.locator('[data-message-key="message:138"], [data-message-key="message:159"]')).toHaveCount(0);
  } finally { await gate.evaluate((queued) => queued.release()); await gate.dispose(); }

  await scroller.press("Home");
  await expect.poll(() => pages.length).toBe(1);
  expect(new URL(pages[0].request().url()).searchParams.get("before_seq")).toBe("100");
  const recentStart = scroller.getByText("Saved row 101", { exact: true });
  await expect(recentStart).toBeInViewport();
  const listHeight = () => scroller.evaluate((element) => element.scrollHeight);
  const readingOffset = () => recentStart.evaluate((element) =>
    element.getBoundingClientRect().top - element.closest(".chat-messages")!.getBoundingClientRect().top);
  const beforePageHeight = await listHeight();
  const beforePageOffset = await readingOffset();
  await pages[0].fulfill({ json: {
    messages: [snoozedQuestionEvent(80), ...Array.from({ length: 19 }, (_, index) => row(81 + index))],
    oldest_loaded_seq: 80, has_more_messages: false,
  } });
  await expect.poll(listHeight).toBeGreaterThan(beforePageHeight + 100);
  await expect(recentStart).toBeInViewport();
  await expect.poll(async () => Math.abs(await readingOffset() - beforePageOffset)).toBeLessThanOrEqual(2);

  replaceOnReconnect({ messages: [...messages, row(160), snoozedQuestionEvent(161)],
    next_message_seq: 162, oldest_loaded_seq: 100, has_more_messages: true });
  await page.getByRole("button", { name: "Jump to latest", exact: true }).click();
  await expect(scroller.getByText("Saved row 160", { exact: true })).toBeInViewport({ ratio: 1 });
  await expect(scroller.locator('[data-message-key="message:161"]')).toHaveCount(0);
  await scroller.press("Home");
  await expect(scroller.getByText("Saved row 81", { exact: true })).toBeInViewport();
  await expect(scroller.locator('[data-message-key="message:80"]')).toHaveCount(0);
  expect(pages).toHaveLength(1);
});

for (const [native, selected, zoom] of [
  [false, false, 1], [false, true, 1], [true, false, 1], [true, true, 1], [false, true, 2.25],
] as const) {
  const source = native ? "native item" : "root text";
  test(`saving a live reply preserves the ${selected ? "selected" : "reading"} paragraph (${source}${zoom === 1 ? "" : `, CSS zoom ${zoom}`})`, async ({ page }, info) => {
    const { scroller, gap, send } = await openChat(page);
    if (zoom !== 1) {
      await scroller.evaluate((element, scale) => { element.style.zoom = String(scale); }, zoom);
      await expect.poll(gap).toBeLessThanOrEqual(2);
    }
    const content = Array.from({ length: 150 }, (_, index) =>
      `Section ${index + 100} contains part of the same reply, with enough words to wrap across the viewport.`).join(" ");
    const runtime = native ? { runtime_metadata: identity("root", "root-item") } : {};
    send({ type: "assistant_delta", content, ...runtime });
    await expect(scroller.getByTestId("streaming-text")).toContainText("Section 249");
    await expect.poll(gap).toBeLessThanOrEqual(2);
    if (!selected) {
      await scrollUpWithWheel(page, scroller, 1120);
      await expect.poll(gap).toBeGreaterThan(900);
    }
    await capturePaint(page, info, async (paintFrames) => {
      const reading = await scroller.evaluateHandle((viewport, { selected, zoom }) => {
        // Move inside the same tall live reply without creating an upward
        // input. This isolates the selection pause from history intent.
        if (selected) viewport.scrollTop -= 1120;
        const bounds = viewport.getBoundingClientRect();
        const live = viewport.querySelector(".msg-streaming-text")?.firstChild;
        if (!live?.textContent) throw new Error("Live reply was not mounted");
        const range = document.createRange();
        const words = [...live.textContent.matchAll(/Section \d{3}/g)];
        const marker = words.find(({ index, 0: text }) => {
          range.setStart(live, index!);
          range.setEnd(live, index! + text.length);
          const rect = range.getBoundingClientRect();
          return rect.top > bounds.top + 100 && rect.bottom < bounds.bottom - 100;
        });
        if (!marker) throw new Error("No live text at the current reading position");
        if (selected) {
          const selection = window.getSelection()!;
          selection.removeAllRanges();
          selection.addRange(range.cloneRange());
        }
        const paragraph = range.getBoundingClientRect();
        const offset = paragraph.top - bounds.top;
        const getOffset = (node: Node | null | undefined) => {
          if (!node?.textContent?.includes(marker[0])) return null;
          const index = node.textContent.indexOf(marker[0]);
          range.setStart(node, index);
          range.setEnd(node, index + marker[0].length);
          return range.getBoundingClientRect().top - viewport.getBoundingClientRect().top - offset;
        };
        const savedText = () => viewport.querySelector('[data-message-key="message:41"] .msg-content p')?.firstChild;
        const nativeFrame = window.requestAnimationFrame;
        let requested = 0;
        if (zoom !== 1) window.requestAnimationFrame = (callback) => { requested++; return nativeFrame(callback); };
        const samples: { at: number; saved: boolean; delta: number | null; requested: number }[] = [];
        let frame = nativeFrame(function sample(at) {
          const saved = savedText();
          samples.push({ at, saved: !!saved, delta: getOffset(saved ?? viewport.querySelector(".msg-streaming-text")?.firstChild), requested });
          frame = nativeFrame(sample);
        });
        return { paragraph: paragraph.toJSON(), currentOffset: () => getOffset(savedText()), quietFrames: async () => {
          for (let i = 0; i < 24; i++) await new Promise<void>((done) => nativeFrame(() => done()));
        }, stop: () => {
          cancelAnimationFrame(frame);
          if (zoom !== 1) window.requestAnimationFrame = nativeFrame;
          return samples;
        } };
      }, { selected, zoom });
      let evidence;
      let savingAt: number | undefined;
      try {
        if (selected) {
          await expect.poll(() => page.evaluate(() => window.getSelection()?.toString())).toMatch(/^Section \d{3}$/);
          await expect(page.getByRole("button", { name: "Jump to latest" })).toHaveCount(0);
        }
        savingAt = await page.evaluate(() => performance.timeOrigin + performance.now());
        send({ type: "assistant_text", seq: 41, content, ...runtime });
        await expect(scroller.getByTestId("streaming-text")).toHaveCount(0);
        await expect.poll(() => reading.evaluate((frame) => Math.abs(frame.currentOffset() ?? Infinity))).toBeLessThanOrEqual(2);
        await expect.poll(gap).toBeGreaterThan(900);
        if (selected) await expect.poll(() => page.evaluate(() => window.getSelection()?.toString())).toMatch(/^Section \d{3}$/);
        if (zoom === 1) await observeFrames(scroller);
        else await reading.evaluate((probe) => probe.quietFrames());
      } finally {
        evidence = await reading.evaluate((frame) => ({ samples: frame.stop(), paragraph: frame.paragraph }));
        await reading.dispose();
        await info.attach("live-transfer-offsets", { body: JSON.stringify({ ...evidence, savingAt, paintFrames }), contentType: "application/json" });
      }
      if (selected) expect(Math.abs(evidence.samples.find((sample) => sample.saved)?.delta ?? Infinity),
        "the saved text first appears at the selected paragraph").toBeLessThanOrEqual(2);
      else expect(evidence.samples.filter(({ delta }) => delta === null || Math.abs(delta) > 2),
        "the same paragraph stays in view through the transfer").toEqual([]);
      if (zoom !== 1) {
        const settled = evidence.samples.slice(-8);
        expect(settled).toHaveLength(8);
        expect(settled.every(({ requested }) => requested === settled[0].requested),
          "the page stops requesting frames after the selected paragraph settles").toBe(true);
      }
    });
    if (selected) {
      await page.evaluate(() => window.getSelection()?.removeAllRanges());
      await expect.poll(gap).toBeLessThanOrEqual(2);
    }
  });
}

for (const opening of ["no displayed rows", "hidden question history", "saved history"]) {
test(`a static tall Footer completes first presentation with ${opening}`, async ({ page }) => {
  const hasDisplayedRows = opening === "saved history";
  const history = opening === "hidden question history" ? {
    messages: [snoozedQuestionEvent(40), snoozedQuestionEvent(41)],
    next_message_seq: 42, oldest_loaded_seq: 40, has_more_messages: false,
  } : hasDisplayedRows ? 40 : 0;
  let gate!: Awaited<ReturnType<typeof holdAnimationFrames>>;
  const { scroller, gap, send } = await openChat(page, history, [], { beforeSelect: async () => {
    gate = await holdAnimationFrames(page);
  } });
  try {
    expect(await scroller.evaluate((element) => getComputedStyle(element).visibility)).toBe("hidden");
    send({ type: "assistant_delta", content: "Static output\n\n".repeat(80) + "### Static Footer final marker" });
    await expect(scroller.getByTestId("streaming-text")).toContainText("Static Footer final marker");
    let beforeCorrection: number | undefined;
    if (!hasDisplayedRows) {
      const nearTail = await scroller.evaluate((viewport) => {
        const footer = viewport.querySelector<HTMLElement>("[data-chat-footer]")!.parentElement!;
        const text = footer.querySelector<HTMLElement>(".msg-streaming-text")!;
        text.style.fontSize = "15.5px";
        text.style.lineHeight = "23.375px";
        const bottom = footer.getBoundingClientRect().bottom - viewport.getBoundingClientRect().top;
        // Place the browser one rounded pixel short with a fractional Footer
        // edge that still needs a real scroll correction.
        footer.style.paddingBottom = `${(Math.ceil(bottom) - bottom + 0.25) % 1}px`;
        viewport.scrollTop = viewport.scrollHeight - viewport.clientHeight - 1;
        return { top: viewport.scrollTop, gap: viewport.scrollHeight - viewport.clientHeight - viewport.scrollTop,
          footerOverhang: footer.getBoundingClientRect().bottom - viewport.getBoundingClientRect().bottom };
      });
      expect(nearTail.gap).toBe(1);
      expect(nearTail.footerOverhang).toBeGreaterThan(1);
      beforeCorrection = nearTail.top;
    }
    expect(await revealWithHeldFrames(scroller, gate), "the last output does not require another token or an idle interval").toBe(true);
    expect(await page.locator("[data-chat-timeout]").count()).toBe(0);
    if (beforeCorrection !== undefined) {
      expect(await scroller.evaluate((viewport) => viewport.scrollTop)).toBeGreaterThan(beforeCorrection);
    }
    expect(await gap()).toBeLessThanOrEqual(1);
    await expectFooterMarkerInViewport(scroller);
    if (!hasDisplayedRows) await expect(scroller.locator("[data-message-key]")).toHaveCount(0);
    if (hasDisplayedRows) {
      // Let Chromium deliver the first upward wheel with the reveal's
      // positioning callback still queued. Late output arrives in that gap.
      expect(await gate.evaluate((queued) => queued.count())).toBeGreaterThan(0);
      const before = await scroller.evaluate((element) => element.scrollTop);
      const box = (await scroller.boundingBox())!;
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.wheel(0, -320);
      const top = () => scroller.evaluate((element) => element.scrollTop);
      await expect.poll(top).toBeLessThan(before - 200);
      const reading = await top();
      send({ type: "assistant_delta", content: "\n\n" + "More output after the first wheel.\n\n".repeat(40) });
      await expect(scroller.getByTestId("streaming-text")).toContainText("More output after the first wheel.");
      expect(await gap()).toBeGreaterThan(700);
      expect(Math.abs(await top() - reading)).toBeLessThanOrEqual(2);
      await gate.evaluate((queued) => queued.release());
      await observeScrollPosition(scroller, reading);
    }
  } finally { await gate.evaluate((queued) => queued.release()); await gate.dispose(); }
});
}

test("first presentation follows a live reply that becomes a saved row before reveal", async ({ page }) => {
  let gate!: Awaited<ReturnType<typeof holdAnimationFrames>>;
  const { scroller, send } = await openChat(page, 0, [], { beforeSelect: async () => {
    gate = await holdAnimationFrames(page);
    await page.addStyleTag({ content: ".chat-messages { zoom: 1.1; }" });
  } });
  try {
    const content = "A pending reply\n\n".repeat(60) + "### Saved before reveal";
    send({ type: "assistant_delta", content });
    await expect(scroller.getByTestId("streaming-text")).toContainText("Saved before reveal");
    send({ type: "assistant_text", seq: 1, content });
    await expect(scroller.getByTestId("streaming-text")).toHaveCount(0);
    expect(await scroller.evaluate((viewport) => getComputedStyle(viewport).visibility)).toBe("hidden");
    await expect.poll(async () => {
      await gate.evaluate((queued) => queued.flush());
      return scroller.evaluate((viewport) => getComputedStyle(viewport).visibility);
    }, { intervals: [0, 25, 50], timeout: 1200 }).toBe("visible");
    const marker = scroller.locator('[data-message-key="message:1"] h3');
    const first = await marker.evaluate((heading) => {
      const rect = heading.getBoundingClientRect();
      const clip = heading.closest(".chat-messages")!.getBoundingClientRect();
      return rect.top >= clip.top && rect.bottom <= clip.bottom + 1;
    });
    expect(first).toBe(true);
    await expect(page.locator("[data-chat-timeout]")).toHaveCount(0);
  } finally { await gate.evaluate((queued) => queued.release()); await gate.dispose(); }
});

test("initial positioning timeout leaves loaded history available and Jump to latest restores the tail", async ({ page }) => {
  let gate!: Awaited<ReturnType<typeof holdAnimationFrames>>;
  const { scroller, gap } = await openChat(page, 40, [], { beforeSelect: async () => { gate = await holdAnimationFrames(page); } });
  try {
    expect(await scroller.evaluate((viewport) => getComputedStyle(viewport).visibility)).toBe("hidden");
    await expect(page.getByText("Automatic positioning did not finish. Loaded content is available.")).toBeVisible();
    await expect(scroller).toBeVisible();
    await gate.evaluate((queued) => queued.release());
    await expect(scroller.getByText("Saved row 1", { exact: true })).toBeInViewport();
    expect(await gap()).toBeGreaterThan(100);
    await page.getByRole("button", { name: "Dismiss positioning notice" }).click();
    await expect(page.locator("[data-chat-timeout]")).toHaveCount(0);
    await page.getByRole("button", { name: "Jump to latest" }).click();
    await expect(scroller.getByText("Saved row 40", { exact: true })).toBeInViewport();
    await expect.poll(gap).toBeLessThanOrEqual(2);
    await expect(page.locator("[data-chat-timeout]")).toHaveCount(0);
  } finally { await gate.evaluate((queued) => queued.release()); await gate.dispose(); }
});

for (const short of [true, false]) {
  test(`a zoomed transcript with a native horizontal scrollbar ${short ? "reveals without timing out" : "keeps its tail through the handoff to following"}`,
    async ({ page }, info) => {
      const count = short ? 2 : 80;
      const marker = "Last paragraph under zoom";
      let gate!: Awaited<ReturnType<typeof holdAnimationFrames>>;
      const { scroller } = await openChat(page, count, [], { beforeSelect: async () => {
        gate = await holdAnimationFrames(page);
        await page.addStyleTag({ content: `
          .chat-messages { zoom: 1.1; flex: none; height: ${short ? 101.5625 : 480.3125}px !important; }
          .chat-messages .msg-content { overflow-wrap: normal; }
        ` });
      }, content: (index) => index === count - 1 ? `${"wide".repeat(300)}\n\n${marker}`
        : `History ${index}\n\n${"A saved paragraph.\n\n".repeat(index % 4)}` });
      try {
        const reading = () => scroller.evaluate((viewport, marker) => {
          const box = viewport.getBoundingClientRect();
          const clipHeight = viewport.querySelector('[data-viewport-type="element"]')!.getBoundingClientRect().height;
          const clipBottom = box.top + clipHeight;
          const content = [...viewport.querySelectorAll(".msg-content p")].find((node) => node.textContent === marker);
          const text = content?.lastChild;
          const range = document.createRange();
          if (text instanceof Text && text.length) {
            range.setStart(text, text.length - 1);
            range.setEnd(text, text.length);
          }
          const rect = range.collapsed ? undefined : range.getBoundingClientRect();
          return {
            horizontalScrollbar: viewport.scrollWidth > viewport.clientWidth && box.bottom > clipBottom + 1,
            tailInView: !!rect && rect.top >= box.top && rect.bottom <= clipBottom + 1,
            top: viewport.scrollTop, clipHeight,
            footerOverhang: viewport.querySelector("[data-chat-footer]")!.parentElement!.getBoundingClientRect().bottom - clipBottom,
            markerTop: rect ? rect.top - box.top : null, markerOverhang: rect ? rect.bottom - clipBottom : null,
          };
        }, marker);
        await expect.poll(async () => {
          await gate.evaluate((queued) => queued.flush());
          return scroller.evaluate((viewport) => getComputedStyle(viewport).visibility);
        }, { intervals: [0, 25, 50], timeout: 1400 }).toBe("visible");
        const reveal = await reading();
        await info.attach("scrollbar-reveal", { body: JSON.stringify(reveal), contentType: "application/json" });
        expect(reveal, JSON.stringify(reveal)).toMatchObject({ horizontalScrollbar: true, tailInView: true });
        await expect(page.locator("[data-chat-timeout]")).toHaveCount(0);

        const writes = await scroller.evaluateHandle((viewport) => {
          const scrollTo = viewport.scrollTo;
          const native = scrollTo.bind(viewport);
          let count = 0;
          viewport.scrollTo = (options?: ScrollToOptions | number, y?: number) => {
            count++;
            if (typeof options === "number") native(options, y ?? 0);
            else native(options);
          };
          return { count: () => count, restore: () => { viewport.scrollTo = scrollTo; } };
        });
        try {
          // The marker can already be visible while the first follow frame is
          // still queued. Let the handoff run on native frames before counting
          // any further position requests.
          const drained = await gate.evaluate((queued, limit) => queued.releaseWhenDrained(limit), observationFrames);
          expect(drained, "the queued handoff retires within the original frame budget").toBe(true);
          const settledWrites = await writes.evaluate((scroll) => scroll.count());
          await expect.poll(reading).toMatchObject({ horizontalScrollbar: true, tailInView: true });
          const following = await reading();
          await info.attach("scrollbar-following", { body: JSON.stringify(following), contentType: "application/json" });
          expect(following).toMatchObject({ horizontalScrollbar: true, tailInView: true });
          await observeFrames(scroller);
          expect(await writes.evaluate((scroll) => scroll.count())).toBe(settledWrites);
        } finally { await writes.evaluate((scroll) => scroll.restore()); await writes.dispose(); }
      } finally { await gate.evaluate((queued) => queued.release()); await gate.dispose(); }
    });
}

test("return to latest consumes an unchanged tail measurement after detail refresh under a static tall Footer", async ({ page }) => {
  const { scroller, gap, send, replaceOnReconnect } = await openChat(page);
  await scroller.press("Home");
  await expect(scroller.getByText("Saved row 1", { exact: true })).toBeInViewport();
  const tail = { role: "assistant" as const, type: "text", seq: 200, content: "Unchanged saved tail",
    created_at: "2026-11-12T00:00:00Z" };
  const snapshot = { messages: [tail],
    oldest_loaded_seq: 200, next_message_seq: 201, has_more_messages: false };
  replaceOnReconnect(snapshot);
  await expect(page.getByText(/The previous reading position is unavailable/)).toBeVisible();
  send({ type: "assistant_delta", content: "Static output\n\n".repeat(80) + "### Static Footer final marker" });
  await expect(scroller.getByTestId("streaming-text")).toContainText("Static Footer final marker");
  await expect.poll(gap).toBeGreaterThan(500);
  // An absolutely positioned timestamp confirms the detail was applied
  // without changing the measured transcript.
  const dimensions = () => scroller.evaluate((viewport) => [viewport.scrollHeight, viewport.clientHeight]);
  const beforeRefresh = await dimensions();
  const refreshedAt = "2026-11-12T00:01:00Z";
  replaceOnReconnect({ ...snapshot, messages: [{ ...tail, created_at: refreshedAt }] });
  await expect(scroller.locator('[data-message-key="message:200"] time')).toHaveAttribute("datetime", refreshedAt);
  await expect.poll(dimensions).toEqual(beforeRefresh);
  await page.getByRole("button", { name: "Jump to latest" }).click();
  await expect.poll(gap).toBeLessThanOrEqual(1);
  await expectFooterMarkerInViewport(scroller);
});

test("a history prepend preserves the selected helper between two newly identified receipts", async ({ page }) => {
  const pages = await mockHistoryPages(page);
  const receipt = (seq: number): Message => ({ role: "tool", type: "tool_result", seq, content: `Receipt ${seq}`,
    runtime_metadata: { request_id: "request", attempt_id: "attempt", tool_call_id: `call-${seq}` } });
  const call = (seq: number, result: number): Message => ({ role: "assistant", type: "tool_use", seq,
    tool_name: "subagent:wait_agent", runtime_metadata: receipt(result).runtime_metadata });
  const card: Message = { role: "system", type: "native_subagent", seq: 201,
    runtime_metadata: { request_id: "request", attempt_id: "attempt", tool_call_id: "child" },
    tool_input: { task_id: "task", card_id: "card", tool_call_id: "child", name: "Explore",
      status: "completed", summary: "Selected answer", prompt: "", description: "", steps: [] } };
  const row = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `Tail ${seq}` });
  const { scroller } = await openChat(page, {
    messages: [receipt(200), card, receipt(202), ...Array.from({ length: 57 }, (_, i) => row(i + 203))],
    next_message_seq: 260, oldest_loaded_seq: 200, has_more_messages: true,
  });
  await expect(scroller.getByText("Tail 259")).toBeInViewport();
  await scroller.press("Home");
  await expect.poll(() => pages.length).toBe(1);
  const toggle = scroller.getByRole("button", { name: /Explore/ });
  await toggle.click();
  const answer = scroller.locator(".subagent-detail .subagent-summary");
  await expect(answer).toBeInViewport();
  await observeFrames(scroller);
  const selected = await selectLiveWords(answer, /Selected/);
  await pages[0].fulfill({ json: {
    messages: [...Array.from({ length: 198 }, (_, i) => row(i)), call(198, 200), call(199, 202)],
    oldest_loaded_seq: 0, has_more_messages: false,
  } });
  await expect(scroller.locator(".assistant-activity-toggle, .subagent-summary-row"))
    .toHaveText([/Assistant activity/, /Explore/, /Assistant activity/]);
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await expectSavedSelection(answer, selected);
  await page.evaluate(() => document.getSelection()?.removeAllRanges());
  await scroller.press("End");
  await expect(scroller.getByText("Tail 259")).toBeInViewport();
  await expect(toggle).toHaveCount(0);
  await observeFrames(scroller);
  for (let i = 0; i < 10 && !await toggle.count(); i++) {
    await scroller.press("PageUp");
    await observeFrames(scroller);
  }
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await toggle.scrollIntoViewIfNeeded();
  await answer.scrollIntoViewIfNeeded();
  await expect(answer).toBeInViewport();
});

for (const standalone of [false, true]) {
test(`a history prepend keeps the selected assistant activity open at its reading position (${standalone ? "unnamed receipt" : "group"})`, async ({ page }) => {
  const pages = await mockHistoryPages(page);
  const row = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `Tail ${seq}` });
  const receipt = (seq: number): Message => ({ role: "tool", type: "tool_result", seq,
    tool_name: "subagent:wait_agent", content: `Waiting receipt ${seq}`, tool_use_id: `tool-${seq}`,
    runtime_metadata: { request_id: "request", attempt_id: "attempt", tool_call_id: `call-${seq}` } });
  const current = receipt(200);
  const earlier: Message = standalone ? { role: "assistant", type: "tool_use", seq: 199,
    tool_name: current.tool_name, tool_use_id: current.tool_use_id, runtime_metadata: current.runtime_metadata } : receipt(199);
  if (standalone) delete current.tool_name;
  const { scroller } = await openChat(page, {
    messages: [current, ...Array.from({ length: 59 }, (_, i) => row(i + 201))],
    next_message_seq: 260, oldest_loaded_seq: 200, has_more_messages: true,
  });
  await expect(scroller.getByText("Tail 259")).toBeInViewport();
  await scroller.press("Home");
  await expect.poll(() => pages.length).toBe(1);
  const toggle = scroller.getByRole("button", { name: /Assistant activity/ });
  if (!standalone) await toggle.click();
  await scroller.getByRole("button", { name: standalone ? /Result.*Waiting receipt 200/ : /Wait for assistants · Returned/ }).click();
  const detail = scroller.locator(".tool-detail").filter({ hasText: "Waiting receipt 200" });
  await expect(detail).toBeInViewport();
  await observeFrames(scroller);
  const node = await detail.evaluateHandle(element => {
    const text = document.createTreeWalker(element, NodeFilter.SHOW_TEXT).nextNode()!;
    document.getSelection()!.setBaseAndExtent(text, 0, text, 7);
    return text;
  });
  const top = () => detail.evaluate(element => element.getBoundingClientRect().top);
  const before = await top();
  await pages[0].fulfill({ json: {
    messages: [...Array.from({ length: 199 }, (_, i) => row(i)), earlier],
    oldest_loaded_seq: 0, has_more_messages: false,
  } });
  await expect(toggle).toHaveText(/Assistant activity · 2 records/);
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await expect(scroller.getByRole("button", { name: /Wait for assistants · Returned/ })).toHaveCount(standalone ? 1 : 2);
  await expect.poll(async () => Math.abs((await top()) - before)).toBeLessThanOrEqual(2);
  await observeFrames(scroller);
  expect(Math.abs((await top()) - before)).toBeLessThanOrEqual(2);
  expect(await node.evaluate(text => text.isConnected && document.getSelection()?.toString())).toBe("Waiting");
});
}

for (const named of [true, false]) {
test(`a history prepend keeps the selected tool result when its opener arrives (named=${named})`, async ({ page }) => {
  const pages = await mockHistoryPages(page);
  const row = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `Tail ${seq}` });
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "read" };
  const detail_ref = "/api/sessions/follow-output/messages/200";
  const result: Message = { role: "tool", type: "tool_result", seq: 200, runtime_metadata,
    tool_name: named ? "Read" : undefined, content: "Result preview", body_state: "preview", detail_ref };
  const { scroller } = await openChat(page, {
    messages: [result, ...Array.from({ length: 59 }, (_, i) => row(i + 201))],
    next_message_seq: 260, oldest_loaded_seq: 200, has_more_messages: true,
  });
  await mockChatGet(page, detail_ref + "?view=browser", route => route.fulfill({ json: {
    ...result, body_state: "inline", content: "Selected full result",
  } }));
  await expect(scroller.getByText("Tail 259")).toBeInViewport();
  await scroller.press("Home");
  await expect.poll(() => pages.length).toBe(1);
  await scroller.getByRole("button", { name: /Result preview/ }).click();
  const detail = scroller.locator(".tool-detail").filter({ hasText: "Selected full result" });
  await expect(detail).toBeInViewport();
  await observeFrames(scroller);
  const node = await detail.evaluateHandle(element => {
    const text = document.createTreeWalker(element, NodeFilter.SHOW_TEXT).nextNode()!;
    document.getSelection()!.setBaseAndExtent(text, 0, text, 8);
    return text;
  });
  const top = () => detail.evaluate(element => element.getBoundingClientRect().top);
  const before = await top();
  const opener: Message = { role: "assistant", type: "tool_use", seq: 199,
    tool_name: "Read", tool_input: { path: "/notes" }, runtime_metadata };
  await pages[0].fulfill({ json: { messages: [...Array.from({ length: 199 }, (_, i) => row(i)), opener],
    oldest_loaded_seq: 0, has_more_messages: false } });
  const paired = scroller.locator("[data-message-key]").filter({ has: page.getByRole("button", { name: /Read.*notes/ }) });
  await expect(paired.locator(".msg-tool-result button[aria-expanded=true]")).toHaveCount(1);
  await expect.poll(async () => Math.abs((await top()) - before)).toBeLessThanOrEqual(2);
  await observeFrames(scroller);
  expect(Math.abs((await top()) - before)).toBeLessThanOrEqual(2);
  expect(await node.evaluate(text => text.isConnected && document.getSelection()?.toString())).toBe("Selected");
});
}

function savedRead(seq: number): [Message, Message] {
  const runtime_metadata: RuntimeMetadata = { ...acpAttempt, tool_call_id: `read-${seq}`,
    record: { version: 1, source: { kind: "claude", session_id: "root" } } };
  return [
    { seq, role: "assistant", type: "tool_use", runtime_metadata, tool_name: "Read", tool_input: { file_path: `/notes/${seq}` } },
    { seq: seq + 1, role: "tool", type: "tool_result", runtime_metadata, tool_name: "Read",
      is_error: false, content: `Saved passage ${seq}` },
  ];
}

function foldingSteps(backend: NonNullable<OpenChatOptions["backend"]>) {
  const names = backend === "codex" ? ["Bash", "Bash", "Bash", "Bash"] :
    backend === "claude-code" ? ["Read", "Glob", "Grep"] : ["read_file", "search_file"];
  const rows: Message[] = [];
  for (const [i, tool_name] of names.entries()) {
    const seq = 6531 + i * 3;
    const id = `call-${seq}`;
    const _acp = { version: 1, kind: i ? "search" : "read", status: "completed" };
    const runtime_metadata = backend === "codex" ? { ...identity("root", id), tool_call_id: id } :
      backend === "claude-code" ? savedRead(seq)[0].runtime_metadata : { ...acpMetadata, tool_call_id: id };
    const common = { tool_name, tool_use_id: id, runtime_metadata };
    if (i) rows.push({ seq: seq - 1, body_state: "inline", ...(backend === "antigravity-cli" ?
      { type: "tool_progress", role: "tool" } : { type: "thinking", role: "assistant" }) });
    rows.push({ ...common, seq, role: "assistant", type: "tool_use", tool_input: backend === "codex" ?
      { command: `echo step-${seq}` } : backend === "claude-code" ? { file_path: "/notes" } : { _acp } });
    rows.push({ ...common, seq: seq + 1, role: "tool", type: "tool_result", is_error: false, content: `Output ${seq}`,
      tool_input: backend === "codex" ? { native_item: { id, type: "commandExecution", exitCode: 0, status: "completed" } } :
        backend === "antigravity-cli" ? { _acp } : undefined });
  }
  return rows;
}

function sendStep(send: (event: Record<string, unknown>) => void, row: Message) {
  const { type, seq, tool_name: tool, tool_input, runtime_metadata, tool_use_id } = row;
  if (type === "thinking" || type === "tool_progress") return send({ ...projections[type].event, seq });
  send({ type, seq, tool, runtime_metadata, tool_use_id, ...(type === "tool_use" ?
    { input: tool_input } : { output: row.content, is_error: false, tool_input }) });
}

for (const [backend, summary] of [
  ["codex", "Ran 4 commands"], ["claude-code", "Read 1 · Listed 1 · Searched 1"], ["antigravity-cli", "Read 1 · Searched 1"],
] as const) {
  test(`hidden records fold live ${backend} steps and agree with a reopened snapshot`, async ({ page }) => {
    const rows = foldingSteps(backend);
    const { scroller, send, session, updateSnapshot } = await openChat(page, 1, [], { backend });
    rows.forEach(row => sendStep(send, row));
    const group = scroller.getByRole("button", { name: summary });
    await expect(group).toHaveAttribute("aria-expanded", "false");
    await group.click();
    const members = scroller.locator(".step-heading.tool-header");
    const calls = rows.filter(row => row.type === "tool_use");
    await expect(members).toHaveCount(calls.length);
    for (const [index, call] of calls.entries()) {
      const button = members.nth(index);
      await expect(button).toContainText(call.tool_name!);
      await button.click();
      const member = button.locator("..");
      await expect(member).toContainText(`Output ${call.seq}`);
      if (backend === "codex") await expect(member).toContainText(`echo step-${call.seq}`);
    }
    await page.getByRole("button", { name: /^Schedules/ }).click();
    await expect(scroller).toBeHidden();
    const last = rows.at(-1)!.seq! + 1;
    updateSnapshot({ messages: [...rows, { role: "assistant", type: "text", seq: last, content: "From history" }],
      next_message_seq: last + 1, oldest_loaded_seq: 6531, has_more_messages: false });
    await page.locator(".session-item", { hasText: session.name }).click();
    await expect(scroller.getByText("From history")).toBeVisible();
    await expect(group).toHaveCount(1);
  });
}

test("hidden records arriving before the first detail response join the saved prefix", async ({ page }) => {
  const rows = foldingSteps("codex");
  const started = deferred<void>(), release = deferred<void>();
  const { scroller, send } = await openChat(page, { messages: rows.slice(0, 2), next_message_seq: 6533,
    oldest_loaded_seq: 6531, has_more_messages: false }, [], {
    beforeDetail: () => { started.resolve(); return release.promise; },
  });
  try {
    await started.promise;
    rows.slice(2).forEach(row => sendStep(send, row));
    // The transcript is mounted but hidden until its first baseline arrives.
    await expect(scroller.getByText("Ran 3 commands", { exact: true })).toBeAttached();
  } finally {
    release.resolve();
  }
  const group = scroller.getByRole("button", { name: "Ran 4 commands" });
  await expect(group).toBeVisible();
  await expect(group).toHaveAttribute("aria-expanded", "false");
});

test("hidden records arriving late join two groups without disturbing the open reader", async ({ page }) => {
  const { scroller, send } = await openChat(page, 40);
  const rows = foldingSteps("codex");
  rows.filter(row => row.seq !== 6536).forEach(row => sendStep(send, row));
  const pairs = scroller.getByRole("button", { name: "Ran 2 commands" });
  await expect(pairs).toHaveCount(2);
  await pairs.last().click();
  const member = scroller.locator(".step-heading.tool-header").first();
  await member.click();
  const passage = scroller.getByText("Output 6537", { exact: true });
  await passage.scrollIntoViewIfNeeded();
  await expect(passage).toBeInViewport();
  await observeFrames(scroller);
  const selection = await selectLiveWords(passage, /Output/);
  const middle = rows.find(row => row.seq === 6536)!;
  sendStep(send, middle);
  sendStep(send, middle);
  await expect(scroller.getByRole("button", { name: "Ran 4 commands" })).toHaveAttribute("aria-expanded", "true");
  const retained = scroller.locator(".step-heading.tool-header").nth(2);
  await expect(retained).toBeFocused();
  await expect(retained).toHaveAttribute("aria-expanded", "true");
  await expectSavedSelection(passage, selection);
  await expect(page.getByRole("button", { name: "Jump to latest" })).toHaveCount(0);
  send({ type: "assistant_text", seq: 6536, content: "Visible between commands" });
  sendStep(send, middle);
  await expect(scroller.getByText("Visible between commands")).toBeVisible();
  await expect(pairs).toHaveCount(2);
});

for (const order of ["before", "after"] as const) {
test(`hidden records arriving ${order} the preview preserve selection and expose new saved output`, async ({ page }) => {
  const { scroller, gap, send } = await openChat(page);
  const preview = "Keep this passage selected";
  const position = { ...projections.thinking.event, seq: 41 };
  if (order === "before") send(position);
  send({ type: "assistant_delta", content: preview });
  send({ type: "assistant_delta", content: "Following native output\n".repeat(12),
    runtime_metadata: identity("root", "following-preview") });
  const live = scroller.locator(".msg-streaming-text").filter({ hasText: preview });
  await expect(scroller.getByText(/Following native output/).last()).toBeInViewport();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  const original = await selectLiveWords(live, /this passage/);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  if (order === "after") send(position);
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  await expectSavedSelection(live, original);
  send({ type: "assistant_text", seq: 41, content: preview + "\n\n" + "New output below.\n\n".repeat(45) });
  const saved = scroller.locator('[data-message-key="message:41"] .msg-content');
  await expect(saved).toContainText(preview);
  await expect(jump).toBeVisible();
  await expectSavedSelection(saved, original);
  await jump.click();
  await expect.poll(gap).toBeLessThanOrEqual(2);
});
}

test("a reconnect receipt reference preserves the focused result and selected preview", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  const runtime_metadata = { ...acpMetadata, tool_call_id: "receipt" };
  const detail_ref = "/api/sessions/follow-output/messages/1";
  const receipt = { kind: "bg" as const, task_id: "original" };
  const messages: MessageInput[] = [
    { role: "assistant", type: "tool_use", seq: 0, runtime_metadata, tool_name: "mcp__bg__run",
      tool_input: { command: "echo original" } },
    { role: "tool", type: "tool_result", seq: 1, runtime_metadata, is_error: false, content: "Preview…",
      body_state: "preview", detail_ref, tool_receipt_deferred: true },
  ];
  const snapshot = { messages, oldest_loaded_seq: 0, next_message_seq: 2, has_more_messages: false };
  const { scroller, replaceOnReconnect } = await openChat(page, snapshot);
  const summary = { id: receipt.task_id, session_id: "follow-output", command: "echo original",
    description: "Original task", status: "running", started_at: "2026-11-20T00:00:00Z",
    output_preview: "", has_output: false, preview_truncated: false };
  const summaries = "/api/sessions/follow-output/bg-task-summaries";
  await mockChatGet(page, summaries, route => route.fulfill({ json: [summary] }));
  await mockChatGet(page, summaries + "/original", route => route.fulfill({ json: summary }));
  let reads = 0;
  const { promise: pending, resolve: release } = deferred<void>();
  await mockChatGet(page, detail_ref + "?view=browser", async route => {
    reads++;
    await pending;
    await route.fulfill({ json: { role: "tool", type: "tool_result", seq: 1, is_error: false,
      runtime_metadata: { ...runtime_metadata, receipt }, content: "Preview and original receipt" } });
  });
  try {
    const result = scroller.getByRole("button", { name: /^Result/ });
    await result.press("Enter");
    await expect(scroller.getByText("Loading full message…")).toBeVisible();
    const button = await result.elementHandle();
    const output = scroller.locator('[data-tool-field="message"]');
    await output.evaluate(el => document.getSelection()!.setBaseAndExtent(el.firstChild!, 7, el.firstChild!, 0));
    replaceOnReconnect({ ...snapshot, next_message_seq: 3, messages: [...messages, {
      role: "tool", type: "tool_patch", seq: 2, runtime_metadata, content: { mode: "update", name: "Run tests" },
      tool_context_refs: [{ seq: 1, type: "tool_result", detail_ref, receipt }],
    }] });
    const details = scroller.getByRole("button", { name: "Tool details", exact: true });
    await expect(details).toHaveAttribute("aria-expanded", "true");
    await expect(scroller.getByTitle("Cancel this background task")).toBeVisible();
    expect(await details.evaluate((el, original) => el === original && el === document.activeElement, button)).toBe(true);
    await page.keyboard.press("Control+c");
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe("Preview");
    release();
    await expect(output).toHaveText("Preview and original receipt");
    await expect(details).toBeFocused();
    expect(await page.evaluate(() => document.getSelection()?.toString())).toBe("Preview");
    expect(reads).toBe(1);
  } finally {
    release();
  }
});

test("a late saved Read keeps selected preview text available to copy", async ({ page, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  const [call, result] = savedRead(0);
  const content = "A selected passage ".repeat(1250);
  const detail_ref = "/api/sessions/follow-output/messages/1";
  const { scroller } = await openChat(page, {
    messages: [call, { ...result, content: content.slice(0, 8187) + "…", body_state: "preview", detail_ref }],
    next_message_seq: 2, oldest_loaded_seq: 0, has_more_messages: false,
  }, [], { backend: "claude-code" });
  const { promise: delayed, resolve: release } = deferred<void>();
  await mockChatGet(page, detail_ref + "?view=browser", async route => {
    await delayed;
    await route.fulfill({ json: { ...result, body_state: "inline", content } });
  });
  try {
    await scroller.getByRole("button", { name: /Read.*notes/ }).click();
    const output = scroller.locator('[data-tool-field="message"]');
    await expect(scroller.getByText("Loading full message…")).toBeVisible();
    await output.evaluate(el => {
      const node = el.firstChild!;
      document.getSelection()!.setBaseAndExtent(node, 12, node, 2);
    });
    release();
    await expect.poll(() => output.textContent().then(text => text?.length)).toBe(content.length);
    expect(await page.evaluate(() => document.getSelection()?.toString())).toBe(content.slice(2, 12));
    await page.keyboard.press("Control+c");
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(content.slice(2, 12));
  } finally {
    release();
  }
});

test("a disconnected history read releases the button before its late response", async ({ page }) => {
  const pages = await mockHistoryPages(page);
  const snapshot = { messages: Array.from({ length: 60 }, (_, i): Message => ({
    role: "assistant", type: "text", seq: i + 200, content: `Tail ${i + 200}`,
  })), next_message_seq: 260, oldest_loaded_seq: 200, has_more_messages: true };
  const { scroller, replaceOnReconnect } = await openChat(page, snapshot);
  await expect(scroller.getByText("Tail 259")).toBeInViewport();
  await scroller.press("Home");
  await expect.poll(() => pages.length).toBe(1);
  const failed = page.waitForEvent("requestfailed", request => request.url() === pages[0].request().url());
  replaceOnReconnect(snapshot);
  await failed;
  const button = scroller.getByRole("button", { name: "Load earlier messages" });
  await expect(button).toBeEnabled();
  await expect(page.locator(".conn-status.on")).toBeVisible();
  await button.click();
  await expect.poll(() => pages.length).toBe(2);
  await pages[0].fulfill({ json: { messages: [{ role: "assistant", type: "text", seq: 199, content: "Retired page" }],
    oldest_loaded_seq: 199, has_more_messages: false } });
  await observeFrames(scroller);
  await expect(scroller.getByText("Retired page")).toHaveCount(0);
  await expect(scroller.getByRole("button", { name: "Loading earlier messages…" })).toHaveAttribute("aria-disabled", "true");
  await pages[1].fulfill({ json: { messages: [{ role: "assistant", type: "text", seq: 199, content: "Current page" }],
    oldest_loaded_seq: 199, has_more_messages: false } });
  await expect(scroller.getByText("Current page")).toBeVisible();
});

test("a standalone step hands its reading position to a new collapsed group on the first frame", async ({ page }) => {
  const pages = await mockHistoryPages(page);
  const row = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `Tail ${seq}` });
  const { scroller } = await openChat(page, {
    messages: [...savedRead(200), ...Array.from({ length: 58 }, (_, i) => row(202 + i))],
    oldest_loaded_seq: 200, next_message_seq: 260, has_more_messages: true,
  }, [], { backend: "claude-code" });
  await expect(scroller.getByText("Tail 259")).toBeInViewport();
  await scroller.press("Home");
  await expect.poll(() => pages.length).toBe(1);
  await expect(scroller.getByRole("button", { name: /Read.*notes\/200/ })).toBeInViewport();
  const measure = await scroller.evaluateHandle(viewport => {
    const samples: (number | null)[] = [];
    let frame = 0;
    const sample = () => {
      const button = [...viewport.querySelectorAll("button")].find(node =>
        node.getAttribute("aria-label") === "Read 2" || node.textContent?.includes("notes/200"));
      const rect = button?.closest("[data-message-key]")?.getBoundingClientRect();
      samples.push(rect ? rect.top - viewport.getBoundingClientRect().top : null);
      frame = requestAnimationFrame(sample);
    };
    sample();
    return () => { cancelAnimationFrame(frame); return samples; };
  });
  await pages[0].fulfill({ json: { messages: [...Array.from({ length: 198 }, (_, i) => row(i)), ...savedRead(198)],
    oldest_loaded_seq: 0, has_more_messages: false } });
  await expect(scroller.getByRole("button", { name: "Read 2" })).toBeInViewport();
  await observeFrames(scroller);
  await observeFrames(scroller);
  const offsets = await measure.evaluate(stop => stop());
  expect(offsets).not.toContain(null);
  expect(Math.max(...offsets.map(y => Math.abs(y! - offsets[0]!)))).toBeLessThanOrEqual(2);
});

for (const phase of ["none", "waiting", "stationary", "drag"]) test(phase !== "none" ?
  `a touch during step regrouping preserves content before release (${phase})` :
  "selected saved step survives paging into a group beside a pending question", async ({ page }) => {
  const pages = await mockHistoryPages(page);
  const row = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `Tail ${seq}` });
  const [call, result] = savedRead(199);
  const detail_ref = "/api/sessions/follow-output/messages/200";
  const question: PendingQuestion = { ...acpAttempt, question_id: "between", message_seq: 196,
    questions: [{ question: "Keep reading?", options: [{ label: "Continue reading" }] }] };
  const { scroller, gap } = await openChat(page, {
    messages: [{ ...result, body_state: "preview", detail_ref }, ...Array.from({ length: 59 }, (_, i) => row(i + 201))],
    next_message_seq: 260, oldest_loaded_seq: 200, has_more_messages: true,
  }, [question], { backend: "claude-code" });
  let reads = 0;
  await mockChatGet(page, detail_ref + "?view=browser", route => {
    reads++;
    return route.fulfill({ json: { ...result, body_state: "inline", content: "Selected full passage" } });
  });
  await expect(scroller.getByText("Tail 259")).toBeInViewport();
  await scroller.press("Home");
  await expect.poll(() => pages.length).toBe(1);
  await scroller.getByRole("button", { name: /Saved passage 199|^Read$/ }).first().click();
  const detail = scroller.getByText("Selected full passage", { exact: true }).first();
  await expect(detail).toBeInViewport();
  await observeFrames(scroller);
  const node = await detail.evaluateHandle(element => {
    const text = document.createTreeWalker(element, NodeFilter.SHOW_TEXT).nextNode()!;
    document.getSelection()!.setBaseAndExtent(text, 0, text, 8);
    return text;
  });
  const top = () => page.evaluate(() => document.getSelection()?.getRangeAt(0).getBoundingClientRect().top ?? -1);
  const before = await top();
  // Start contact during the publication commit, before correction frames.
  const contact = phase !== "none" ? await scroller.evaluateHandle((viewport, { phase, before }) => {
    const touch = (clientY: number) => new Touch({ identifier: 17, target: viewport, clientX: 100, clientY });
    const snapshot = () => {
      const selection = document.getSelection();
      return { scroll: viewport.scrollTop, slots: viewport.querySelectorAll("[data-index]").length,
        text: selection?.toString(), top: selection?.rangeCount ? selection.getRangeAt(0).getBoundingClientRect().top : null };
    };
    let began: ReturnType<typeof snapshot> | undefined;
    const begin = () => {
      if (began || phase !== "waiting" && !viewport.querySelector('[data-index="190"]')) return;
      const point = snapshot();
      if (phase === "drag" && (point.scroll < 5000 || point.top === null || Math.abs(point.top - before) > 2)) return;
      began = point;
      observer.disconnect();
      const finger = touch(80);
      viewport.dispatchEvent(new TouchEvent("touchstart", { bubbles: true, touches: [finger], changedTouches: [finger] }));
    };
    const observer = new MutationObserver(begin);
    observer.observe(viewport, { childList: true, subtree: true, attributes: true, attributeFilter: ["style", "data-index"] });
    viewport.addEventListener("scroll", begin);
    if (phase === "waiting") begin();
    return {
      started: () => began,
      snapshot,
      move() {
        if (!began) throw new Error("Contact missed temporary range");
        const finger = touch(580);
        viewport.dispatchEvent(new TouchEvent("touchmove", { bubbles: true, touches: [finger], changedTouches: [finger] }));
        // Synthetic touch events do not perform the browser's scroll.
        viewport.scrollTop = 0;
      },
      release() {
        observer.disconnect();
        viewport.removeEventListener("scroll", begin);
        viewport.dispatchEvent(new TouchEvent("touchend", { bubbles: true, touches: [], changedTouches: [touch(phase === "drag" ? 580 : 80)] }));
      },
    };
  }, { phase, before }) : null;
  const trace = await scroller.evaluateHandle(viewport => {
    const samples: { at: number; mounted: number; slots: number; top: number | null; scroll: number }[] = [];
    let frame = 0;
    const sample = () => {
      const selection = document.getSelection();
      const rect = selection?.toString() === "Selected" ? selection.getRangeAt(0).getBoundingClientRect() : null;
      samples.push({ at: performance.now(), slots: viewport.querySelectorAll("[data-index]").length,
        mounted: viewport.querySelectorAll("[data-message-key]").length,
        top: rect?.top ?? null, scroll: viewport.scrollTop });
      frame = requestAnimationFrame(sample);
    };
    sample();
    return () => { cancelAnimationFrame(frame); return samples; };
  });
  await pages[0].fulfill({ json: { messages: [...Array.from({ length: 192 }, (_, i) => row(i)),
    ...savedRead(192), ...savedRead(194),
    { role: "assistant", type: "question_request", seq: 196, tool_use_id: "between", tool_input: question },
    ...savedRead(197), call], oldest_loaded_seq: 0, has_more_messages: false } });
  if (contact) {
    try {
      await expect.poll(() => contact.evaluate(control => control.started())).toBeDefined();
      const started = await contact.evaluate(control => control.started());
      if (phase === "waiting") expect(started!.scroll).toBe(0);
      else expect(started!.slots).toBeGreaterThan(100);
      if (phase === "drag") {
        await contact.evaluate(control => control.move());
        await expect(scroller.getByText("Tail 0", { exact: true })).toBeInViewport();
      } else {
        await observeFrames(scroller);
        await observeFrames(scroller);
        expect(await page.evaluate(() => document.getSelection()?.toString())).toBe("Selected");
        expect(Math.abs((await top()) - before)).toBeLessThanOrEqual(2);
      }
    } finally {
      const held = await contact.evaluate(control => ({ started: control.started(), latest: control.snapshot() }));
      const samples = await trace.evaluate(stop => stop());
      await writeFile(test.info().outputPath("held.json"), JSON.stringify({ before, held, samples }));
      await page.screenshot({ path: test.info().outputPath("held.png") });
      await contact.evaluate(control => control.release());
      if (phase !== "drag") {
        expect(samples.filter(s => s.top === null || Math.abs(s.top - before) > 2)).toEqual([]);
      }
    }
    if (phase === "drag") {
      await observeFrames(scroller);
      await expect(scroller.getByText("Tail 0", { exact: true })).toBeInViewport();
    } else {
      await expect(scroller.getByRole("button", { name: "Read 2", exact: true })).toHaveCount(2);
      await observeFrames(scroller);
      expect(Math.abs((await top()) - before)).toBeLessThanOrEqual(2);
    }
    return;
  }
  const groups = scroller.getByRole("button", { name: "Read 2", exact: true });
  await expect(groups).toHaveCount(2);
  await expect(groups.last()).toHaveAttribute("aria-expanded", "true");
  await expect(scroller.getByRole("button", { name: /Read.*notes\/199/ })).toHaveAttribute("aria-expanded", "true");
  await observeFrames(scroller);
  await observeFrames(scroller);
  const samples = await trace.evaluate(stop => stop());
  await writeFile(test.info().outputPath("selected-step-frames.json"), JSON.stringify(samples));
  const layout = await page.evaluate(start => performance.getEntriesByType("long-animation-frame")
    .filter(entry => entry.startTime >= start).map(entry => entry.toJSON()), samples[0].at);
  await writeFile(test.info().outputPath("selected-step-layout.json"), JSON.stringify(layout));
  expect(samples.filter(sample => sample.top === null || Math.abs(sample.top - before) > 2)).toEqual([]);
  expect(Math.max(...samples.map(sample => sample.mounted))).toBeLessThan(60);
  expect(samples.at(-1)!.mounted).toBeLessThan(60);
  expect(await node.evaluate(text => {
    const selection = document.getSelection();
    return text.isConnected && selection?.anchorNode === text && selection.focusNode === text && selection.toString();
  })).toBe("Selected");
  expect(Math.abs((await top()) - before)).toBeLessThanOrEqual(2);
  expect(reads).toBe(1);
  await scroller.getByText("Continue reading").click();
  await expect(scroller.getByRole("button", { name: "Submit" })).toBeEnabled();
  const parked = await scroller.evaluate(el => el.scrollTop);
  await scroller.press("End");
  // Virtualization can unmount the detail while End is still scrolling.
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await expect(detail).toHaveCount(0);
  await scroller.evaluate((el, y) => { el.scrollTop = y; }, parked);
  await expect(detail).toBeVisible();
  await groups.last().click();
  await expect(detail).toHaveCount(0);
  await groups.last().click();
  await expect(detail).toBeVisible();
  expect(reads).toBe(1);
});

test("an adjacent settlement preserves the selected passage while the previous step joins a group", async ({ page }) => {
  const [second, result] = savedRead(43);
  const prefix = Array.from({ length: 40 }, (_, i): Message => ({ role: "assistant", type: "text", seq: i + 1, content: `Line ${i}` }));
  const { scroller, send } = await openChat(page, {
    messages: [...prefix, ...savedRead(41), second], next_message_seq: 44, oldest_loaded_seq: 1, has_more_messages: false,
  }, [], { backend: "claude-code" });
  const member = scroller.getByRole("button", { name: /Read.*notes\/41/ });
  await expect(member).toBeInViewport();
  await member.click();
  const passage = scroller.getByText("Saved passage 41");
  await passage.scrollIntoViewIfNeeded();
  await observeFrames(scroller);
  const selected = await selectLiveWords(passage, /passage/);
  send({ type: "tool_result", seq: 44, output: result.content, tool: "Read", runtime_metadata: result.runtime_metadata,
    tool_use_id: "read-43", is_error: false });
  await expect(scroller.getByRole("button", { name: "Read 2" })).toHaveAttribute("aria-expanded", "true");
  await expectSavedSelection(passage, selected);
});

test("focused step stays in the joined list through settlement, blur and a late failure", async ({ page }) => {
  const [second, result] = savedRead(3);
  const { scroller, send } = await openChat(page, {
    messages: [...savedRead(1), second], next_message_seq: 4, oldest_loaded_seq: 1, has_more_messages: false,
  }, [], { backend: "claude-code" });
  const member = scroller.getByRole("button", { name: /Read.*notes\/3/ });
  await expect(member).toBeInViewport();
  await member.focus();
  send({ type: "tool_result", seq: 4, output: result.content, tool: "Read", runtime_metadata: result.runtime_metadata,
    tool_use_id: "read-3", is_error: false });
  const group = scroller.getByRole("button", { name: "Read 2" });
  await expect(group).toHaveAttribute("aria-expanded", "true");
  await expect(member).toBeFocused();
  await expect(scroller.getByText("Saved passage 3")).toBeVisible();
  await group.focus();
  await expect(member).toHaveAttribute("aria-expanded", "true");
  const next = (seq: number, error: boolean) => {
    const common = { runtime_metadata: savedRead(seq)[0].runtime_metadata, tool_use_id: `read-${seq}`, tool: "Read" };
    send({ ...common, type: "tool_use", seq, input: { file_path: `/notes/${seq}` } });
    send({ ...common, type: "tool_result", seq: seq + 1, output: error ? "Missing file" : "ok", is_error: error });
  };
  next(5, false);
  const larger = scroller.getByRole("button", { name: "Read 3" });
  await expect(larger).toHaveAttribute("aria-expanded", "true");
  next(7, true);
  await expect(scroller.getByRole("button", { name: /Read.*Failed.*Missing file/ })).toBeVisible();
  await larger.press("Space");
  await expect(larger).toBeFocused();
  await expect(member).toHaveCount(0);
  await larger.press("Enter");
  await expect(scroller.getByText("Saved passage 3")).toBeVisible();
});

test("a group header anchors a prefix merge, collapse and reopening after virtual scrolling", async ({ page }) => {
  const pages = await mockHistoryPages(page);
  const row = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `Tail ${seq}` });
  const { scroller, gap } = await openChat(page, {
    messages: [...savedRead(200), ...savedRead(202), ...Array.from({ length: 56 }, (_, i) => row(i + 204))],
    oldest_loaded_seq: 200, next_message_seq: 260, has_more_messages: true,
  }, [], { backend: "claude-code" });
  await expect(scroller.getByText("Tail 259")).toBeInViewport();
  await scroller.press("Home");
  await expect.poll(() => pages.length).toBe(1);
  const group = scroller.getByRole("button", { name: /^Read [24]$/ });
  await group.press("Enter");
  const member = scroller.getByRole("button", { name: /Read.*notes\/202/ });
  await member.press("Space");
  const passage = scroller.getByText("Saved passage 202");
  await expect(passage).toBeInViewport();
  await group.focus();
  await observeFrames(scroller);
  const top = () => group.evaluate(element => element.getBoundingClientRect().top);
  const before = await top();
  await pages[0].fulfill({ json: { messages: [...Array.from({ length: 196 }, (_, i) => row(i)),
    ...savedRead(196), ...savedRead(198)], oldest_loaded_seq: 0, has_more_messages: false } });
  await expect(scroller.getByRole("button", { name: "Read 4" })).toBeInViewport();
  await observeFrames(scroller);
  await expect(group).toBeFocused();
  expect(Math.abs((await top()) - before)).toBeLessThanOrEqual(2);
  await expect(passage).toBeInViewport();
  await group.press("Space");
  await expect(member).toHaveCount(0);
  await observeFrames(scroller);
  expect(Math.abs((await top()) - before)).toBeLessThanOrEqual(2);
  await group.press("Enter");
  await expect(passage).toBeInViewport();
  const parked = await scroller.evaluate(el => el.scrollTop);
  await scroller.press("End");
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await expect(group).toHaveCount(0);
  await scroller.evaluate((el, y) => { el.scrollTop = y; }, parked);
  await expect(passage).toBeInViewport();
});

test("a nonempty replacement window uses the current list and keeps history usable", async ({ page }) => {
  const pages = await mockHistoryPages(page);
  const { scroller, gap, send, session, replaceOnReconnect } = await openChat(page);
  const original = await scroller.elementHandle();
  await scroller.press("Home");
  await expect(scroller.getByText("Saved row 1", { exact: true })).toBeVisible();
  const row = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `Replacement row ${seq}` });
  replaceOnReconnect({ messages: Array.from({ length: 60 }, (_, index) => row(index + 200)),
    next_message_seq: 260, oldest_loaded_seq: 200, has_more_messages: true });
  await expect(page.getByText(/The previous reading position is unavailable/)).toBeVisible();
  await expect(scroller.getByText("Replacement row 200", { exact: true })).toBeInViewport();
  expect(await scroller.evaluate((element, old) => element === old, original)).toBe(true);
  const readingTop = await scroller.evaluate((element) => element.scrollTop);
  const height = () => scroller.evaluate((viewport) => viewport.scrollHeight);
  const beforeOutput = await height();
  const appended = { seq: 260, content: "After the replacement" };
  send({ type: "assistant_text", ...appended });
  // The appended row is still outside the mounted range at this reading position.
  await expect.poll(() => page.evaluate(async ({ sessionId, appended }) => {
    const modulePath = "/src/stores/sessionStore.ts";
    const { useSessionStore }: typeof import("../src/stores/sessionStore") = await import(modulePath);
    return useSessionStore.getState().messages[sessionId]?.some((message) =>
      message.seq === appended.seq && message.content === appended.content);
  }, { sessionId: session.id, appended })).toBe(true);
  await expect.poll(height).toBeGreaterThan(beforeOutput);
  const jump = page.getByRole("button", { name: "Jump to latest" });
  await expect(jump).toBeVisible();
  await observeScrollPosition(scroller, readingTop, 0);
  await jump.click();
  const tail = scroller.locator('[data-message-key="message:260"] .msg-content');
  await expect(tail).toHaveText(appended.content);
  await expect(tail).toBeInViewport();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await scroller.press("Home");
  await expect.poll(() => pages.length).toBe(1);
  expect(new URL(pages[0].request().url()).searchParams.get("before_seq")).toBe("200");
  await pages[0].fulfill({ json: { messages: Array.from({ length: 15 }, (_, index) => row(index + 185)),
    oldest_loaded_seq: 185, has_more_messages: false } });
  await expect(scroller.getByText("Loading earlier messages…", { exact: true })).toHaveCount(0);
  await scroller.press("Home");
  await expect(scroller.getByText("Replacement row 185", { exact: true })).toBeInViewport();
});

test("a tall replacement reaches its actual tail without paging before navigation", async ({ page }) => {
  const pages = await mockHistoryPages(page);
  const { scroller, gap, send, replaceOnReconnect } = await openChat(page);
  const content = "Replacement reading\n\n" + Array.from({ length: 45 }, (_, index) =>
    `### Paragraph ${index + 1}\n\nA long saved explanation keeps its reading position when new output arrives. ` +
    "这是需要连续阅读的历史正文，正在查看的段落不应因其他更新反复计算。\n\n" +
    `| name | value |\n| --- | --- |\n| item ${index + 1} | $x^2 + y^2$ |\n\n`).join("");
  replaceOnReconnect({ messages: [
    { role: "user", type: "text", seq: 200, content: "Replacement question" },
    { role: "assistant", type: "text", seq: 201, content },
    { role: "assistant", type: "text", seq: 202, content: "Replacement tail" },
  ], next_message_seq: 203, oldest_loaded_seq: 200, has_more_messages: true });
  await expect(scroller.locator('[data-message-key="message:201"]')).toBeAttached();
  await expect(scroller.getByText("Replacement tail", { exact: true })).toBeInViewport();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await observeTail(scroller, 2 * observationFrames);
  expect(pages, "a replacement's transient top must not request history and pause following").toHaveLength(0);
  send({ type: "assistant_text", seq: 203, content: "After the tall replacement" });
  await expect(scroller.getByText("After the tall replacement", { exact: true })).toBeInViewport();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  // Genuine navigation still grants paging after the replacement settles.
  await scroller.press("Home");
  await expect.poll(() => pages.length).toBe(1);
  expect(new URL(pages[0].request().url()).searchParams.get("before_seq")).toBe("200");
  await pages[0].fulfill({ json: { messages: [
    { role: "assistant", type: "text", seq: 199, content: "Earlier replacement history" },
  ], oldest_loaded_seq: 199, has_more_messages: false } });
  await expect(scroller.getByText("Earlier replacement history", { exact: true })).toBeAttached();
});

for (const keepFocus of [true, false]) {
  test(`history retry preserves the reader and hands off only its own focus (keepFocus=${keepFocus})`, async ({ page }) => {
    const pages = await mockHistoryPages(page);
    const row = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `History ${seq}` });
    const { scroller, gap } = await openChat(page, {
      messages: [row(200), { role: "tool", type: "tool_result", seq: 201, tool_name: "Read", content: "Opened preview",
        runtime_metadata: { request_id: "request", attempt_id: "attempt", tool_call_id: "read" } }, row(202)],
      oldest_loaded_seq: 200, next_message_seq: 203, has_more_messages: true,
    });
    const toggle = scroller.getByRole("button", { name: /^Result/ });
    await toggle.click();
    const detail = scroller.locator(".tool-detail").filter({ hasText: "Opened preview" });
    await expect(detail).toBeInViewport();
    const top = () => detail.evaluate(el => el.getBoundingClientRect().top);
    const load = scroller.getByRole("button", { name: "Load earlier messages" });
    const busy = scroller.getByRole("button", { name: "Loading earlier messages…" });
    await load.focus();
    await observeFrames(scroller);
    const original = await load.evaluateHandle(button => button);
    const initial = await top();
    await page.keyboard.press("Enter");
    await expect.poll(() => pages.length).toBe(1);
    await expect(busy).toBeDisabled();
    await expect(busy).toBeFocused();
    await page.keyboard.press("Enter");
    await observeFrames(scroller);
    expect(pages).toHaveLength(1);
    expect(Math.abs(await top() - initial)).toBeLessThanOrEqual(2);
    await pages[0].fulfill({ status: 503, json: { detail: "Unavailable" } });
    await expect(load).toBeFocused();
    await page.keyboard.press("Enter");
    await expect.poll(() => pages.length).toBe(2);
    await pages[1].fulfill({ json: { messages: Array.from({ length: 20 }, (_, i) => row(180 + i)),
      oldest_loaded_seq: 180, has_more_messages: true } });
    await expect(load).toBeFocused();
    // A short tail can only be restored as far as the physical bottom.
    await expect.poll(gap).toBeLessThanOrEqual(2);
    await observeFrames(scroller);
    expect(await original.evaluate(el => el === document.activeElement)).toBe(true);
    await expect(detail).toBeInViewport();
    await expect(toggle).toHaveAttribute("aria-expanded", "true");

    await page.keyboard.press("Enter");
    await expect.poll(() => pages.length).toBe(3);
    if (!keepFocus) await toggle.focus();
    await observeFrames(scroller);
    const beforeEnd = await top();
    await pages[2].fulfill({ json: { messages: [], oldest_loaded_seq: null, has_more_messages: false } });
    await expect(busy).toHaveCount(0);
    await expect(load).toHaveCount(0);
    await expect(keepFocus ? scroller : toggle).toBeFocused();
    await observeFrames(scroller);
    expect(Math.abs(await top() - beforeEnd)).toBeLessThanOrEqual(2);
    await expect(detail).toBeInViewport();
  });
}

test("an empty displayed window keeps manual history retry and later automatic paging usable", async ({ page }) => {
  const pages = await mockHistoryPages(page);
  const { scroller, gap, replaceOnReconnect } = await openChat(page);
  replaceOnReconnect({ messages: [{ role: "assistant", type: "thinking", seq: 200, content: "Saved reasoning" }],
    next_message_seq: 201, oldest_loaded_seq: 200, has_more_messages: true });
  const load = scroller.getByRole("button", { name: "Load earlier messages" });
  await expect(load).toBeVisible();
  await expect(scroller.locator("[data-message-key]")).toHaveCount(0);
  await observeFrames(scroller);
  expect(pages, "mount-time top must not fetch an older page").toHaveLength(0);
  await load.click(); await expect.poll(() => pages.length).toBe(1);
  await pages[0].fulfill({ status: 503, json: { detail: "Temporary history read failure" } });
  await expect(load).toBeVisible(); await observeFrames(scroller);
  expect(pages, "a failed read does not retry itself").toHaveLength(1);
  await load.click(); await expect.poll(() => pages.length).toBe(2);
  const row = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `Recovered row ${seq}` });
  await pages[1].fulfill({ json: { messages: Array.from({ length: 15 }, (_, index) => row(index + 185)),
    oldest_loaded_seq: 185, has_more_messages: true } });
  await expect(scroller.getByText("Recovered row 185", { exact: true })).toBeAttached();
  await observeFrames(scroller);
  expect(pages, "manual recovery does not loop at the old top").toHaveLength(2);
  await scroller.press("End");
  await expect(scroller.getByText("Recovered row 199", { exact: true })).toBeInViewport();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await scroller.press("Home"); await expect.poll(() => pages.length).toBe(3);
  expect(new URL(pages[2].request().url()).searchParams.get("before_seq")).toBe("185");
  await pages[2].fulfill({ json: { messages: Array.from({ length: 15 }, (_, index) => row(index + 170)),
    oldest_loaded_seq: 170, has_more_messages: false } });
  await expect(scroller.getByText("Loading earlier messages…", { exact: true })).toHaveCount(0);
  await scroller.press("Home");
  await expect(scroller.getByText("Recovered row 170", { exact: true })).toBeInViewport();
});

for (const opening of ["empty", "tall tail"] as const) {
test(`a replacement with ${opening} settles and follows its last output`, async ({ page }) => {
  const { scroller, gap, send, output, replaceOnReconnect } = await openChat(page);
  const content = Array.from({ length: 80 }, (_, index) => `Saved paragraph ${index + 1}\n\n`).join("") +
    "### Initial final marker";
  replaceOnReconnect({ messages: opening === "empty" ? [] :
    [{ role: "assistant", type: "text", seq: 200, content }],
    next_message_seq: 201, oldest_loaded_seq: opening === "empty" ? 0 : 200, has_more_messages: false });
  if (opening === "empty") await expect(scroller.locator("[data-message-key]")).toHaveCount(0);
  else await expect(scroller.getByRole("heading", { name: "Initial final marker" })).toBeInViewport();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await observeTail(scroller);
  send({ type: "assistant_delta", content: output("Final streaming output") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("Final streaming output line 12");
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await observeTail(scroller);
  send({ type: "assistant_text", seq: 201, content: "Saved final output\n\n### Persisted final marker" });
  await expect(scroller.getByTestId("streaming-text")).toHaveCount(0);
  await expect(scroller.getByRole("heading", { name: "Persisted final marker" })).toBeInViewport();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await observeTail(scroller);
});
}

test("navigation before the initial target retires it through late viewport measurement", async ({ page }) => {
  let gate!: Awaited<ReturnType<typeof page.evaluateHandle<{
    flush: () => void; release: () => void; writes: () => number;
  }>>>;
  const { scroller } = await openChat(page, 60, [], { beforeSelect: async () => {
    gate = await page.evaluateHandle(() => {
      const request = window.requestAnimationFrame, cancel = window.cancelAnimationFrame;
      const scroll = HTMLElement.prototype.scrollTo;
      let serial = 0, writes = 0;
      const pending = new Map<number, FrameRequestCallback>();
      HTMLElement.prototype.scrollTo = function (...args: any[]) {
        if (this.classList.contains("chat-messages") && (args[0]?.top ?? args[1]) > 50) writes++;
        (scroll as any).apply(this, args);
      };
      window.requestAnimationFrame = (callback) => { const id = --serial; pending.set(id, callback); return id; };
      window.cancelAnimationFrame = (id) => { if (id < 0) pending.delete(id); else cancel(id); };
      return { writes: () => writes,
        flush: () => { for (const id of [...pending.keys()]) { const callback = pending.get(id); pending.delete(id); callback?.(performance.now()); } },
        release: () => { window.requestAnimationFrame = request; window.cancelAnimationFrame = cancel;
          HTMLElement.prototype.scrollTo = scroll;
          for (const callback of pending.values()) request(callback); pending.clear(); },
      };
    });
  } });
  try {
    await expect.poll(async () => {
      const extent = await scroller.evaluate((element) => element.scrollHeight - element.clientHeight);
      if (extent > 300) return extent;
      expect(await gate.evaluate((queued) => queued.writes())).toBe(0);
      await gate.evaluate((queued) => queued.flush());
      return scroller.evaluate((element) => element.scrollHeight - element.clientHeight);
    }).toBeGreaterThan(300);
    expect(await gate.evaluate((queued) => queued.writes())).toBe(0);
    await page.getByLabel("Conversation preparation").press("PageDown");
    const reading = await scroller.evaluate((element) => {
      element.scrollTop = 200;
      element.style.flex = "none";
      element.style.height = `${element.clientHeight - 80}px`;
      return element.scrollTop;
    });
    expect(reading).toBe(200);
    await gate.evaluate((queued) => queued.release());
    await observeScrollPosition(scroller, reading);
    await expect(scroller).toBeVisible();
  } finally { await gate.evaluate((queued) => queued.release()); await gate.dispose(); }
});

test("a late downward scroll after expansion cannot restore follow intent", async ({ page }) => {
  await mockHelperDetails(page, 41);
  const { scroller, gap, send, output } = await openChat(page);
  send({ type: "subagent", ...helper, seq: 41 });
  const card = scroller.locator(".subagent-card");
  await expect(card).toBeVisible();
  await expect(card.locator(".subagent-summary-row")).toBeInViewport();
  await card.locator(".subagent-summary-row").click();
  await card.getByText("View saved log").click();
  await expect(card.getByText("Helper history was not collected. Viewing it cannot recover missing content.")).toBeVisible();
  await expect.poll(gap).toBeGreaterThan(2);
  // Simulate a late position notification from earlier application/layout
  // work, without a new downward input from the reader.
  const scrollEnd = await trackScrollEnd(scroller);
  try {
    const top = await scroller.evaluate((element) => {
      element.scrollTop = element.scrollHeight;
      return element.scrollTop;
    });
    await expect.poll(() => scrollEnd.evaluate((event) => event.settledTop())).toBe(top);
  } finally {
    await scrollEnd.evaluate((event) => event.stop());
    await scrollEnd.dispose();
  }
  const reading = await scroller.evaluate((element) => element.scrollTop);
  send({ type: "assistant_delta", content: output("After the stale scroll") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("After the stale scroll line 12");
  await observeScrollPosition(scroller, reading);
});

for (const release of ["clear selection", "click return"] as const) {
test(`a reply selection keeps the current paragraph visible until ${release}`, async ({ page }) => {
  const { scroller, gap, send } = await openChat(page);
  const paragraph = scroller.getByText("Saved row 40", { exact: true });
  await expect(paragraph).toBeInViewport({ ratio: 1 });
  const selected = await paragraph.evaluate((element) => {
    const selection = window.getSelection()!;
    selection.selectAllChildren(element);
    return selection.toString();
  });
  expect(selected).toBe("Saved row 40");
  const movement = await trackTop(paragraph);
  const viewport = await scroller.boundingBox();
  send({ type: "assistant_delta", content: "An additional line of output.\n".repeat(24) + "Static Footer final marker" });
  await expect(scroller.getByTestId("streaming-text")).toContainText("Static Footer final marker");
  await observeFrames(scroller);
  await expect(paragraph).toBeInViewport({ ratio: 1 });
  expect(await movement.evaluate((tracker) => tracker.stop())).toBeLessThanOrEqual(2);
  await movement.dispose();
  expect(await gap()).toBeGreaterThan(150);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toBeVisible();
  expect(await scroller.boundingBox()).toEqual(viewport);

  if (release === "clear selection") await page.evaluate(() => window.getSelection()?.removeAllRanges());
  else {
    await jump.click();
    await expect(scroller).toBeFocused();
    expect(await page.evaluate(() => window.getSelection()?.toString())).toBe("");
  }
  await expectFooterMarkerInViewport(scroller);
  await expect(jump).toHaveCount(0);
});
}

test("a saved background result offers a return when its summary leaves the selection viewport", async ({ page }) => {
  const { scroller, send } = await openChat(page);
  const paragraph = scroller.getByText("Saved row 40", { exact: true });
  await expect(paragraph).toBeInViewport({ ratio: 1 });
  await paragraph.evaluate((element) => window.getSelection()!.selectAllChildren(element));
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);

  const summary = "Background task finished with its result. ".repeat(18).trim();
  send({ type: "user_message", seq: 41, content: `[bg-task-result] ${summary}\nDetails remain collapsed.` });
  const result = scroller.getByRole("button", { name: summary });
  await expect(result).toBeAttached();
  await expect(jump).toBeVisible();
  await expect(paragraph).toBeInViewport({ ratio: 1 });
  await expect(result).not.toBeInViewport({ ratio: 1 });
  await expect(page.getByText("Details remain collapsed.", { exact: true })).toHaveCount(0);
});

for (const kind of ["bg", "delegation"]) {
  test(`a direct ${kind} receipt preserves the selected launch arguments`, async ({ page }) => {
    const { scroller, send } = await openChat(page, 4);
    const bg = kind === "bg";
    const tool = bg ? "mcp__bg__run" : "mcp__ask_agent__ask";
    const request = "Check selected lines";
    const started_at = "2026-11-20T00:00:00Z";
    const runtime_metadata = { ...acpAttempt, tool_call_id: "launch", ...(!bg && {
      record: { version: 1, source: { kind: "claude", session_id: "root" } },
    }) };
    const call = { tool, tool_use_id: "launch" };
    send({ ...call, type: "tool_use", seq: 5, runtime_metadata,
      input: bg ? { command: "echo selected" } : { name: "Vera", request } });
    const heading = scroller.getByRole("button", { name: tool });
    await heading.press("Enter");
    const text = scroller.locator("pre").filter({ hasText: "selected" });
    await text.evaluate(node => {
      const start = node.textContent!.indexOf("selected");
      document.getSelection()!.setBaseAndExtent(node.firstChild!, start + 8, node.firstChild!, start);
    });
    await expect(heading).toBeFocused();
    const original = await heading.elementHandle();
    if (!original) throw new Error("Launch heading disappeared before receipt");
    const top = await text.evaluate(el => el.getBoundingClientRect().top);
    const base = "/api/sessions/follow-output/";
    const receipt = bg ? { kind, task_id: "job" } : { kind, delegation_id: "child", work_id: "ours" };
    const summary = { id: "job", session_id: "follow-output", command: "echo selected", started_at,
      description: null, status: "running", output_preview: "", has_output: false, preview_truncated: false };
    const round = { ...receipt, parent_session_id: "follow-output", target_agent_id: "vera", target_agent_name: "Vera",
      sub_session_id: "child", state: "running", request, created_at: started_at, finished_at: null, error: null };
    const ready = deferred<void>();
    await mockChatGet(page, base + (bg ? "bg-task-summaries/job" : "delegations"), async route => {
      await ready.promise;
      await route.fulfill({ json: bg ? summary : [round] });
    });
    try {
      send({ ...call, type: "tool_result", seq: 6, output: "Launch accepted", is_error: false,
        runtime_metadata: { ...runtime_metadata, receipt } });
      await expect(scroller.getByText(bg ? /Loading bg task job/ : /Round details unavailable/)).toBeVisible();
      await expect.poll(() => original.evaluate(el => el === document.activeElement)).toBe(true);
      expect(await page.evaluate(() => document.getSelection()?.toString())).toBe("selected");
    } finally {
      ready.resolve();
    }
    await expect(scroller.getByTitle(bg ? "Cancel this background task" : "Cancel delegation")).toBeVisible();
    expect(await original.evaluate(el => el === document.activeElement && el.getAttribute("aria-expanded") === "true")).toBe(true);
    expect(await page.evaluate(() => document.getSelection()?.toString())).toBe("selected");
    expect(Math.abs(await text.evaluate(el => el.getBoundingClientRect().top) - top)).toBeLessThanOrEqual(2);
  });
}

test("an unmounted delegation hides the matched receipt but reports a failed launch", async ({ page }) => {
  const round = { delegation_id: "child", work_id: "ours", parent_session_id: "follow-output",
    target_agent_id: "vera", target_agent_name: "Vera", sub_session_id: "child", state: "running",
    request: "Check notes", created_at: "2026-11-20T00:00:00Z", finished_at: null, error: null };
  const { scroller, send } = await openChat(page, 4, [], { beforeSelect: async () => {
    await mockChatGet(page, "/api/sessions/follow-output/delegations", route => route.fulfill({ json: [round] }));
  } });
  const reference = "/api/sessions/follow-output/messages/5";
  await mockChatGet(page, reference + "?view=browser", route => route.fulfill({ json: {
    role: "assistant", type: "text", seq: 5, content: "Earlier output.\n\n".repeat(55),
  } }));
  send({ type: "assistant_text", seq: 5, content: "Earlier preview", body_state: "preview", detail_ref: reference });
  const call = { tool: "mcp__ask_agent__ask", input: { name: "Vera", request: round.request } };
  const first = { ...acpAttempt, tool_call_id: "first" };
  const second = { ...acpAttempt, tool_call_id: "second" };
  send({ ...call, type: "tool_use", seq: 6, runtime_metadata: first });
  send({ ...call, type: "tool_use", seq: 7, runtime_metadata: second });
  const waiting = scroller.getByText("awaiting receipt");
  await expect(waiting).toHaveCount(2);
  await scroller.getByRole("button", { name: "View full message" }).click();
  await expect(waiting).toHaveCount(0);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  send({ type: "tool_result", seq: 8, output: "Started delegation", is_error: false,
    runtime_metadata: { ...first, receipt: { kind: "delegation", delegation_id: "child", work_id: "ours" } } });
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  send({ type: "tool_result", seq: 9, output: "Launch failed", is_error: true, runtime_metadata: second });
  await expect(jump).toBeVisible();
  await jump.click();
  await expect(scroller.getByText("Launch failed")).toBeInViewport();
  await expect(scroller.getByTitle("Cancel delegation")).toHaveCount(1);
  await expect(scroller.getByRole("button", { name: "Tool details" })).toHaveAttribute("aria-expanded", "false");
});

for (const { position, recover = false, reshaped = false } of [
  { position: "visible" }, { position: "below" }, { position: "unmounted" },
  { position: "below", recover: true }, { position: "unmounted", recover: true },
  { position: "below", reshaped: true }, { position: "unmounted", reshaped: true },
]) {
  const scenario = position + (recover ? " after 404" : reshaped ? " with reshaped Arabic" : "");
  test(`a late delegation diagnostic offers a jump only for new text on this round (${scenario})`, async ({ page }) => {
    const virtual = position === "unmounted";
    const round = { delegation_id: "child", work_id: "ours", parent_session_id: "follow-output",
      target_agent_id: "vera", target_agent_name: "Vera", sub_session_id: "child", state: "failed",
      request: "Check notes", created_at: "2026-11-20T00:00:00Z", finished_at: "2026-11-20T00:01:00Z",
      error: reshaped ? "\u0644\u0627" : "Worker exited" };
    const path = "/api/sessions/follow-output/delegations";
    let missing = false;
    const { scroller, send } = await openChat(page, 4, [], { beforeSelect: async () => {
      await mockChatGet(page, path, route => route.fulfill({ json: missing ? [] : [round] }));
      if (recover) await mockChatGet(page, path + "/child/rounds/ours", route =>
        route.fulfill({ status: 404, json: { detail: "Round no longer listed" } }));
    } });
    const ref = "/api/sessions/follow-output/messages/5";
    await mockChatGet(page, ref + "?view=browser", route => route.fulfill({ json: {
      role: "assistant", type: "text", seq: 5, content: "Earlier output.\n\n".repeat(virtual ? 55 : position === "visible" ? 2 : 12),
    } }));
    send({ type: "assistant_text", seq: 5, content: "Earlier preview", body_state: "preview", detail_ref: ref });
    const identity = { ...acpAttempt, tool_call_id: "launch" };
    send({ type: "tool_use", seq: 6, tool: "mcp__ask_agent__ask", runtime_metadata: identity,
      input: { name: "Vera", request: round.request } });
    send({ type: "tool_result", seq: 7, output: "Accepted", is_error: false,
      runtime_metadata: { ...identity, receipt: { kind: "delegation", delegation_id: "child", work_id: "ours" } } });
    const error = scroller.getByText(round.error);
    await expect(error).toBeInViewport();
    if (recover) {
      const details = scroller.getByRole("button", { name: "Tool details" });
      await details.click();
      await details.click();
      missing = true;
      await scroller.getByRole("button", { name: "Refresh status" }).click();
      await expect(scroller.getByText(/HTTP 404.*Round no longer listed/).first()).toBeVisible();
      await expect(error).toHaveCount(0);
    }
    await scroller.getByRole("button", { name: "View full message" }).click();
    const card = scroller.locator(".agent-delegation-request");
    if (position === "visible") await expect(error).toBeInViewport();
    else await expect(card).not.toBeInViewport();
    await expect(card).toHaveCount(virtual ? 0 : 1);
    const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
    await expect(jump).toHaveCount(0);
    missing = false;
    send({ type: "delegation_delivery", delegation: { ...round, work_id: "other", error: "Other failure" } });
    send({ type: "delegation_delivery", delegation: { ...round, terminal_disposition: "unknown" } });
    if (!virtual) await expect(error).toBeAttached();
    await observeFrames(scroller);
    await expect(jump).toHaveCount(0);
    if (reshaped) {
      // A standalone zero-width space adds no ink. A joiner between lam and alef reshapes the text.
      send({ type: "delegation_delivery", delegation: { ...round, error: round.error + "\u200b" } });
      await observeFrames(scroller);
      await expect(jump).toHaveCount(0);
    } else if (!recover && position !== "visible") {
      for (const suffix of ["\u2800", "\u2800\u200b\u2800"]) {
        const error = round.error + suffix;
        send({ type: "delegation_delivery", delegation: { ...round, error } });
        if (!virtual) await expect(card.locator('[data-diagnostic="error"]')).toHaveText(error);
        await observeFrames(scroller);
        await expect(jump).toHaveCount(0);
      }
    }
    const updatedError = reshaped ? "\u0644\u200d\u0627\u200b" : "Worker exited unexpectedly";
    const diagnosis = virtual || reshaped ? { error: updatedError } : { terminal_delivery_error: "Parent closed" };
    send({ type: "delegation_delivery", delegation: { ...round, ...diagnosis } });
    if (position === "visible") {
      await expect(scroller.getByText("Parent closed")).toBeInViewport();
      await observeFrames(scroller);
      await expect(jump).toHaveCount(0);
      return;
    }
    await expect(jump).toBeVisible();
    await jump.click();
    await expect(scroller.getByText(virtual || reshaped ? updatedError : "Parent closed")).toBeInViewport();
  });
}

for (const virtual of [false, true]) {
  test(`a hidden background receipt offers no jump until readable output arrives (virtual=${virtual})`, async ({ page }) => {
    const { scroller, send } = await openChat(page, 4);
    const reference = "/api/sessions/follow-output/messages/5";
    await mockChatGet(page, reference + "?view=browser", route => route.fulfill({ json: {
      role: "assistant", type: "text", seq: 5, content: "Earlier output.\n\n".repeat(virtual ? 55 : 12),
    } }));
    send({ type: "assistant_text", seq: 5, content: "Earlier preview", body_state: "preview", detail_ref: reference });
    const call = { tool: "mcp__bg__run", tool_use_id: "launch" };
    const identity = { ...acpAttempt, tool_call_id: "job" };
    const started_at = "2026-11-20T00:00:00Z";
    const summary = { id: "job", session_id: "follow-output", command: "echo preview", description: null,
      started_at, status: "running", output_preview: "", has_output: false, preview_truncated: false };
    const summaryPath = "/api/sessions/follow-output/bg-task-summaries/job";
    await mockChatGet(page, summaryPath, route => route.fulfill({ json: summary }));
    send({ ...call, type: "tool_use", seq: 6, runtime_metadata: identity, input: { command: "echo preview" } });
    send({ type: "bg_started", task_id: "job", command: "echo preview", started_at });
    const waiting = scroller.getByText("Waiting for background task receipt…");
    await expect(waiting).toBeInViewport();
    await scroller.getByRole("button", { name: "View full message" }).click();
    if (virtual) await expect(waiting).toHaveCount(0);
    else {
      await expect(waiting).not.toBeInViewport();
      await expect(waiting).toBeAttached();
    }
    const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
    await expect(jump).toHaveCount(0);
    send({ ...call, type: "tool_result", seq: 7, output: "Started background command job", is_error: false,
      runtime_metadata: { ...identity, receipt: { kind: "bg", task_id: "job" } } });
    await observeFrames(scroller);
    await expect(jump).toHaveCount(0);
    const completed_at = "2026-11-20T00:01:00Z";
    await mockChatGet(page, summaryPath, route => route.fulfill({ json: {
      ...summary, status: "completed", completed_at, exit_code: 0, output_preview: "preview", has_output: true,
    } }));
    send({ type: "bg_completed", task_id: "job", status: "completed", completed_at, exit_code: 0 });
    await expect(jump).toBeVisible();
    await jump.click();
    await expect(scroller.getByRole("button", { name: "Tool details" })).toHaveAttribute("aria-expanded", "false");
    await expect(scroller.getByText("preview", { exact: true })).toBeInViewport();
  });
}

for (const { label, offscreen = false, observesStart = true, clipping, mounted = false, reshaped = false, blank = false } of [
  { label: "visible output" },
  { label: "offscreen output", offscreen: true },
  { label: "offscreen output without the start event", offscreen: true, observesStart: false },
  { label: "clipped output in an offscreen mounted card", offscreen: true, clipping: "outside", mounted: true },
  { label: "clipped output in an unmounted card", offscreen: true, clipping: "outside" },
  { label: "ellipsis-replaced output in an offscreen mounted card", offscreen: true, clipping: "ellipsis", mounted: true },
  { label: "ellipsis-replaced output in an unmounted card", offscreen: true, clipping: "ellipsis" },
  { label: "one readable glyph in an unmounted card", offscreen: true, clipping: "one glyph" },
  { label: "reshaped Arabic output in an offscreen mounted card", offscreen: true, mounted: true, reshaped: true },
  { label: "reshaped Arabic output in an unmounted card", offscreen: true, reshaped: true },
  { label: "appended Braille blank in an offscreen mounted card", offscreen: true, mounted: true, blank: true },
  { label: "appended Braille blank in an unmounted card", offscreen: true, blank: true },
]) {
test(`a completed task's ${label} respects reading without fetching full output`, async ({ page }) => {
  const { scroller, gap, send } = await openChat(page, 4);
  if (clipping) await page.addStyleTag({ content: ".chat-messages { max-width: 300px }" });
  if (clipping === "ellipsis" || clipping === "one glyph") {
    await page.addStyleTag({ content: ".octo-bgtask-chip .font-mono.truncate { max-width: 19.5ch }" });
  }
  const sessionId = "follow-output";
  const taskId = "background-preview";
  const startedAt = "2026-11-20T00:00:00Z";
  const prefix = clipping === "ellipsis" ? 18 : clipping === "one glyph" ? 17 : 110;
  const initialOutput = blank ? "Worker exited" : "\u0644\u0627";
  const updating = blank || reshaped;
  const preview = blank ? initialOutput + "\u2800" : reshaped ? "\u0644\u200d\u0627" :
    clipping ? "\u00a0".repeat(prefix) + "RESULT" : "A newly saved background output preview";
  const summaryPath = `/api/sessions/${sessionId}/bg-task-summaries/${taskId}`;
  const completion = { type: "bg_completed", task_id: taskId, status: "completed", completed_at: "2026-11-20T00:01:00Z", exit_code: 0 };
  const taskSummary = (output: string) => ({ id: taskId, session_id: sessionId, command: "echo preview",
    description: null, status: "completed", started_at: startedAt, completed_at: completion.completed_at,
    exit_code: 0, output_preview: output, has_output: true, preview_truncated: false });
  let summaryReads = 0;
  let fullReads = 0;
  const { promise: holdSummary, resolve: releaseSummary } = deferred<void>();
  const reference = `/api/sessions/${sessionId}/messages/5`;
  await mockChatGet(page, `${reference}?view=browser`, (route) => route.fulfill({ json: {
    role: "assistant", type: "text", seq: 5, content: "Keep reading this reply.\n\n".repeat(mounted ? updating ? 17 : 9 : 55),
  } }));
  await mockChatGet(page, summaryPath, (route) => route.fulfill({ status: 404, json: { detail: "Summary not ready" } }));
  send({ type: "assistant_text", seq: 5, content: "Long reply preview", body_state: "preview", detail_ref: reference });
  if (observesStart) send({ type: "bg_started", task_id: taskId, command: "echo preview", started_at: startedAt });
  send({ type: "tool_use", seq: 6, tool: "mcp__bg__run", input: { command: "echo preview" },
    runtime_metadata: { request_id: "request", attempt_id: "attempt", tool_call_id: taskId,
      receipt: { kind: "bg", task_id: taskId } } });
  const toolRow = scroller.locator(".octo-bgtask-chip");
  await expect(toolRow).toBeInViewport();
  if (observesStart) await expect(scroller.getByRole("button", { name: "Expand bg task" })).toBeInViewport();
  else await expect(scroller.getByRole("button", { name: "Retry task summary" })).toBeInViewport();
  const output = scroller.locator("[data-bg-output]");
  if (updating) {
    const { promise: holdFirst, resolve: releaseFirst } = deferred<void>();
    await mockChatGet(page, summaryPath, async (route) => {
      const initial = ++summaryReads === 1;
      await (initial ? holdFirst : holdSummary);
      return route.fulfill({ json: taskSummary(initial ? initialOutput : preview) });
    });
    try {
      send(completion);
      await expect.poll(() => summaryReads).toBe(1);
      // The second event arrives while the first confirmation is in flight.
      send(completion);
      await observeFrames(scroller);
    } finally {
      releaseFirst();
    }
    await expect(output).toHaveText(initialOutput);
    await expect.poll(() => summaryReads).toBe(2);
  }
  if (offscreen) {
    await scroller.getByRole("button", { name: "View full message" }).click();
    if (mounted) {
      await expect.poll(gap).toBeGreaterThan(80);
      await expect(toolRow).toBeAttached();
      await expect(toolRow).not.toBeInViewport();
    } else {
      await expect.poll(gap).toBeGreaterThan(500);
      await expect(toolRow).toHaveCount(0);
    }
  } else {
    const paragraph = scroller.getByText("Saved row 4", { exact: true });
    await expect(paragraph).toBeInViewport({ ratio: 1 });
    await paragraph.evaluate((element) => window.getSelection()!.selectAllChildren(element));
  }
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);

  await mockChatGet(page, `/api/sessions/${sessionId}/bg-tasks/${taskId}`, (route) => {
    fullReads++;
    return route.fulfill({ status: 503, json: {} });
  });
  if (!updating) await mockChatGet(page, summaryPath, async (route) => {
    summaryReads++;
    await holdSummary;
    return route.fulfill({ json: taskSummary(preview) });
  });
  const summary = page.waitForResponse((response) => response.url().endsWith(`/bg-task-summaries/${taskId}`));
  if (!updating) send(completion);
  try {
    await expect.poll(() => summaryReads).toBe(updating ? 2 : 1);
    await observeFrames(scroller);
    await expect(jump).toHaveCount(0);
  } finally {
    releaseSummary();
  }
  await (await summary).finished();
  if (clipping) {
    await observeFrames(scroller);
    const offers = await jump.count();
    if (mounted) {
      await expect(output).toBeAttached();
      await expect(output).not.toBeInViewport();
    }
    await scroller.press("End");
    await expect(output).toBeInViewport();
    const glyphSpace = await output.evaluate((element) => {
      const text = element.firstChild!;
      const range = document.createRange();
      const start = text.textContent!.indexOf("RESULT");
      range.setStart(text, start);
      range.setEnd(text, start + 1);
      const glyph = range.getBoundingClientRect();
      return { advance: glyph.width, remaining: element.getBoundingClientRect().right - glyph.left };
    });
    if (clipping === "outside") {
      expect(glyphSpace.remaining).toBeLessThanOrEqual(0);
    } else {
      const cells = clipping === "ellipsis" ? 1 : 2;
      expect(glyphSpace.remaining).toBeGreaterThanOrEqual(glyphSpace.advance * cells - 0.02);
      expect(glyphSpace.remaining).toBeLessThan(glyphSpace.advance * (cells + 1));
      // An equal-width substitution changes the paint only when the first
      // output glyph survives the browser's ellipsis.
      const originalPaint = await output.screenshot();
      const paintChanged = await output.evaluate((element) => {
        const text = element.firstChild as Text;
        text.data = text.data.replace("RESULT", "XESULT");
        return text.data.endsWith("XESULT");
      });
      expect(paintChanged).toBe(true);
      expect(originalPaint.equals(await output.screenshot())).toBe(clipping === "ellipsis");
    }
    expect(fullReads).toBe(0);
    expect(offers).toBe(clipping === "one glyph" ? 1 : 0);
    return;
  }
  if (updating && mounted) await expect(output).toHaveText(preview);
  if (blank) {
    await observeFrames(scroller);
    await expect(jump).toHaveCount(0);
    await scroller.press("End");
  } else if (offscreen) {
    await expect(jump).toBeVisible();
    await jump.click();
  }
  await expect(scroller.getByText(preview, { exact: true })).toBeInViewport({ ratio: 1 });
  if (reshaped) {
    const reshapedWidth = (await output.boundingBox())!.width;
    await output.evaluate((element, text) => { (element.firstChild as Text).data = text; }, initialOutput);
    expect(reshapedWidth).toBeGreaterThan((await output.boundingBox())!.width);
  }
  await expect(jump).toHaveCount(0);
  if (!offscreen) expect(await page.evaluate(() => window.getSelection()?.toString())).toBe("Saved row 4");
  expect(fullReads).toBe(0);
});
}

test("clearing selected text uses the current navigation intent", async ({ page }) => {
  const { scroller, gap, send, output } = await openChat(page);
  const paragraph = scroller.getByText("Saved row 40", { exact: true });
  const select = () => paragraph.evaluate((element) => window.getSelection()!.selectAllChildren(element));
  const selection = () => page.evaluate(() => window.getSelection()?.toString());
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await select();
  await scroller.hover();
  await page.mouse.wheel(0, -240);
  await expect(jump).toBeVisible();
  expect(await selection()).toBe("Saved row 40");
  const reader = scroller.getByText("Saved row 34", { exact: true });
  await expect(reader).toBeInViewport({ ratio: 1 });
  const movement = await trackTop(reader);
  await page.evaluate(() => window.getSelection()?.removeAllRanges());
  send({ type: "assistant_delta", content: output("After clearing while reading") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("After clearing while reading line 12");
  await observeFrames(scroller);
  expect(await movement.evaluate((tracker) => tracker.stop())).toBeLessThanOrEqual(2);
  await movement.dispose();

  await scroller.hover();
  await page.mouse.wheel(0, 10000);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  const tail = scroller.locator(".msg-streaming-text");
  await tail.evaluate((element) => window.getSelection()!.selectAllChildren(element));
  await page.mouse.wheel(0, 200);
  await expect.poll(selection).toContain("After clearing while reading");
  await expect(jump).toHaveCount(0);
  const tailTop = (await tail.boundingBox())!.y;
  send({ type: "assistant_delta", content: output("After navigating with a selection") + "Static Footer final marker" });
  await expect(jump).toBeVisible();
  expect(Math.abs((await tail.boundingBox())!.y - tailTop)).toBeLessThanOrEqual(2);
  await page.evaluate(() => window.getSelection()?.removeAllRanges());
  await expectFooterMarkerInViewport(scroller);
});

test("appending to a live reply preserves the selected text offsets", async ({ page }) => {
  const { scroller, gap, send } = await openChat(page);
  send({ type: "assistant_delta", content: "Read these words while the reply continues." });
  const live = scroller.locator(".msg-streaming-text");
  await expect(live).toBeInViewport({ ratio: 1 });
  await expect.poll(gap).toBeLessThanOrEqual(2);
  const selected = await live.evaluate((body) => {
    const range = document.createRange();
    range.setStart(body.firstChild!, 5);
    range.setEnd(body.firstChild!, 16);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    return selection.toString();
  });
  expect(selected).toBe("these words");
  const movement = await trackTop(live);
  send({ type: "assistant_delta", content: "\nMore of the same reply.\n".repeat(24) + "Static Footer final marker" });
  await expect(live).toContainText("Static Footer final marker");
  await observeFrames(scroller);
  expect(await page.evaluate(() => window.getSelection()?.toString())).toBe(selected);
  expect(await movement.evaluate((tracker) => tracker.stop())).toBeLessThanOrEqual(2);
  await movement.dispose();
});

test("saving the second native preview keeps its selection alongside existing history", async ({ page }) => {
  const { scroller, gap, send } = await openChat(page);
  const first = identity("root", "first-preview");
  const second = identity("root", "second-preview");
  send({ type: "assistant_delta", content: "First native preview", runtime_metadata: first });
  send({ type: "assistant_delta", content: "The second native preview", runtime_metadata: second });
  const live = scroller.locator(".msg-streaming-text").filter({ hasText: "The second native preview" });
  await expect(live).toBeInViewport({ ratio: 1 });
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await expect(scroller.getByText("Saved row 40", { exact: true })).toBeInViewport();
  const offset = await live.evaluate((body) => {
    const range = document.createRange();
    range.setStart(body.firstChild!, 4);
    range.setEnd(body.firstChild!, 17);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    return range.getBoundingClientRect().top;
  });
  send({ type: "assistant_text", seq: 41, content: "The second native preview", runtime_metadata: second });
  await expect(scroller.getByText("The second native preview", { exact: true })).toBeInViewport();
  await expect(live).toHaveCount(0);
  await expectSavedSelection(scroller.locator('[data-message-key="message:41"] .msg-content'), { text: "second native", top: offset });
});

test("saving Markdown keeps the selected occurrence after a link destination disappears", async ({ page }) => {
  const { scroller, gap, send } = await openChat(page);
  const source = "[link](https://example.invalid/token)\n\nFirst token to read.\n\nSecond token to read.";
  send({ type: "assistant_delta", content: source });
  send({ type: "assistant_delta", content: "Following native output\n".repeat(10), runtime_metadata: identity("root", "following-item") });
  const live = scroller.locator(".msg-streaming-text").filter({ hasText: "First token to read." });
  await expect(live).toBeInViewport();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  const original = await live.evaluate((body) => {
    const text = body.firstChild!;
    const index = text.textContent!.indexOf("First token") + "First ".length;
    const range = document.createRange();
    range.setStart(text, index);
    range.setEnd(text, index + "token".length);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    const viewport = body.closest<HTMLElement>(".chat-messages")!;
    viewport.scrollTop -= 64;
    return { text: range.toString(), top: range.getBoundingClientRect().top };
  });
  send({ type: "assistant_text", seq: 41, content: source });
  const paragraph = scroller.locator('[data-message-key="message:41"] .msg-content p').filter({ hasText: /^First token to read\.$/ });
  await expect(paragraph).toBeInViewport();
  expect(original.text).toBe("token");
  await expectSavedSelection(paragraph, original);
});

async function expectSavedSelection(owner: Locator, expected: { text: string; top?: number }) {
  const probe = await owner.evaluateHandle((element, expected) => {
    const mismatch = () => {
      const selection = window.getSelection()!;
      const range = selection.rangeCount ? selection.getRangeAt(0) : null;
      const text = selection.toString();
      const top = range?.getClientRects()[0]?.top ?? null;
      const inside = element.isConnected && !!range && element.contains(range.startContainer) &&
        element.contains(range.endContainer);
      if (text === expected.text && inside && top !== null &&
          (expected.top === undefined || Math.abs(top - expected.top) <= 2)) return null;
      return { text, top, inside, expected };
    };
    return { mismatch, observe: async (frames: number) => {
      for (let frame = 0; frame < frames; frame++) {
        await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
        const failure = mismatch();
        if (failure) return { frame: frame + 1, ...failure };
      }
      return null;
    } };
  }, expected);
  try {
    await expect.poll(() => probe.evaluate((selection) => selection.mismatch())).toBeNull();
    const drift = await probe.evaluate((selection, frames) => selection.observe(frames), observationFrames);
    expect(drift, "the saved selection stays within its text and position throughout the observation").toBeNull();
  } finally {
    await probe.dispose();
  }
}

async function selectLiveWords(body: Locator, pattern: RegExp) {
  return body.evaluate((element, source) => {
    const viewport = element.closest<HTMLElement>(".chat-messages")!;
    const bounds = viewport.getBoundingClientRect();
    const range = document.createRange();
    const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
    for (let text = walker.nextNode(); text; text = walker.nextNode()) {
      for (const match of text.textContent!.matchAll(new RegExp(source, "g"))) {
        range.setStart(text, match.index!);
        range.setEnd(text, match.index! + match[0].length);
        const line = range.getBoundingClientRect();
        if (line.top < bounds.top + 20 || line.bottom > bounds.bottom - 20) continue;
        const selection = window.getSelection()!;
        selection.removeAllRanges();
        selection.addRange(range);
        return { text: match[0], top: line.top };
      }
    }
    throw new Error("No selectable words in the scrollport");
  }, pattern.source);
}

function textInScrollport(body: Locator, phrase: string) {
  return body.evaluate((element, phrase) => {
    const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
    const bounds = element.closest(".chat-messages")!.getBoundingClientRect();
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const index = node.textContent!.indexOf(phrase);
      if (index < 0) continue;
      const range = document.createRange();
      range.setStart(node, index);
      range.setEnd(node, index + phrase.length);
      const line = range.getBoundingClientRect();
      if (line.height > 0 && line.top >= bounds.top && line.bottom <= bounds.bottom + 1) return true;
    }
    return false;
  }, phrase);
}

test("saving a table with a positioned file link preserves the text selection and reading position", async ({ page }) => {
  const { scroller, gap, send } = await openChat(page);
  const before = "| Result |\n| --- |\n| [Report](notes/report.md:12) Keep this passage |";
  send({ type: "assistant_delta", content: before });
  send({ type: "assistant_delta", content: "Following native output\n".repeat(12),
    runtime_metadata: identity("root", "following-file-link") });
  const live = scroller.locator(".msg-streaming-text").filter({ hasText: "Keep this passage" });
  await expect(scroller.locator(".msg-streaming-text").filter({ hasText: "Following native output" })).toBeInViewport();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await expect(live).toBeInViewport();
  const original = await selectLiveWords(live, /this passage/);
  const after = "\n\n" + "New content outside the current reading viewport.\n\n".repeat(45) + "Last new line";
  send({ type: "assistant_text", seq: 41, content: before + after });
  const saved = scroller.locator('[data-message-key="message:41"] .msg-content');
  await expect(saved.getByRole("button", { name: "Open file: Report at line 12" })).toBeInViewport();
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toBeVisible();
  await expectSavedSelection(saved.locator("td"), original);
  expect(await textInScrollport(saved, "Last new line")).toBe(false);
  await jump.click();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await expect.poll(() => textInScrollport(saved, "Last new line")).toBe(true);
});

for (const format of ["quote", "fenced code", "task list"] as const) {
test(`saving a multi-line ${format} preserves the selected word and exposes new lines beyond the viewport`, async ({ page }) => {
  const { scroller, gap, send } = await openChat(page);
  const line = format === "quote" ? "> " : format === "task list" ? "  " : "";
  const opening = format === "quote" ? "> " : format === "task list" ? "- [x] " : "```text\n";
  const preview = opening + "Opening line\n" + line + "Read this token here\n" + line + "Last seen line";
  send({ type: "assistant_delta", content: preview });
  send({ type: "assistant_delta", content: "Following native output\n".repeat(12), runtime_metadata: identity("root", "following-format-item") });
  const live = scroller.locator(".msg-streaming-text").filter({ hasText: "Read this token here" });
  await expect(live).toBeInViewport();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  const original = await selectLiveWords(live, /this token/);
  const addition = ("\n" + line + "New content outside the current reading viewport.").repeat(45) + "\n" + line + "Last new line";
  send({ type: "assistant_text", seq: 41, content: preview + addition + (format === "fenced code" ? "\n```" : "") });
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  const saved = scroller.locator('[data-message-key="message:41"] .msg-content');
  await expect(live).toHaveCount(0);
  await expect(jump).toBeVisible();
  await expectSavedSelection(saved, original);
  expect(await textInScrollport(saved, "Last new line")).toBe(false);
  await jump.click();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await expect.poll(() => textInScrollport(saved, "Last new line")).toBe(true);
});
}

for (const { expression, word, fraction } of [
  { expression: "x+y", word: /x(?=[+$])/, fraction: undefined },
  { expression: "a^2+x", word: /x(?=[+$])/, fraction: undefined },
  { expression: "x/y", word: /x\/y/, fraction: undefined },
  { expression: String.raw`\alpha+x`, word: /\+/, fraction: undefined },
  { expression: String.raw`\frac{x}{x}`, word: /x(?=\}\{)/, fraction: "numerator" },
  { expression: String.raw`\frac{x}{x}`, word: /x(?=\}\$)/, fraction: "denominator" },
]) {
test(`saving a formula keeps the selected literal characters and their offset: ${expression} ${fraction ?? word.source}`, async ({ page }) => {
  let releaseFonts!: () => void;
  const fontsMayFinish = new Promise<void>((resolve) => { releaseFonts = resolve; });
  await page.route(/KaTeX_.*\.woff2$/, async (route) => {
    await fontsMayFinish;
    await route.fallback();
  });
  const { scroller, gap, send } = await openChat(page);
  const source = `Keep $${expression}$ beside the original line`;
  send({ type: "assistant_delta", content: source });
  send({ type: "assistant_delta", content: "Following native output\n".repeat(12), runtime_metadata: identity("root", "following-math-item") });
  const live = scroller.locator(".msg-streaming-text").filter({ hasText: "beside the original line" });
  await expect(live).toBeInViewport();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  const original = await selectLiveWords(live, word);
  // Leave room for the alignment while the reader holds the selection.
  send({ type: "assistant_delta", content: "More following native output\n".repeat(4),
    runtime_metadata: identity("root", "following-math-item") });
  await expect.poll(gap).toBeGreaterThan(12);
  send({ type: "assistant_text", seq: 41, content: source });
  await expect(live).toHaveCount(0);
  const formula = scroller.locator(".katex-html");
  await expect(formula).toBeInViewport();
  await expect.poll(() => page.evaluate(() => document.fonts.status)).toBe("loading");
  releaseFonts();
  await page.evaluate(() => document.fonts.ready);
  await expectSavedSelection(formula, original);
  const saved = await scroller.evaluate((viewport) => {
    const selection = window.getSelection()!;
    const range = selection.rangeCount ? selection.getRangeAt(0) : undefined;
    return { text: selection.toString(), top: range?.getClientRects()[0]?.top,
      spansMultipleNodes: range?.startContainer !== range?.endContainer,
      scrollTop: viewport.scrollTop, maximum: viewport.scrollHeight - viewport.clientHeight };
  });
  expect(saved.text).toBe(original.text);
  expect(saved.top).toBeDefined();
  if (expression === "x/y") expect(saved.spansMultipleNodes).toBe(true);
  if (fraction) {
    const glyphs = await formula.evaluate((element) => {
      const range = document.createRange();
      const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
      const tops = [];
      for (let node = walker.nextNode(); node; node = walker.nextNode()) {
        if (node.textContent === "x") {
          range.selectNodeContents(node);
          tops.push(range.getBoundingClientRect().top);
        }
      }
      return tops.sort((a, b) => a - b);
    });
    expect(glyphs).toHaveLength(2);
    expect(glyphs[1] - glyphs[0]).toBeGreaterThan(8);
    expect(saved.top).toBe(glyphs[fraction === "numerator" ? 0 : 1]);
  }
  expect(Math.abs(saved.top! - original.top), JSON.stringify({ original, saved })).toBeLessThanOrEqual(2);
});
}

test("a later reply offers return while the selected formula is waiting for fonts", async ({ page }) => {
  let releaseFonts!: () => void;
  const fontsMayFinish = new Promise<void>((resolve) => { releaseFonts = resolve; });
  await page.route(/KaTeX_.*\.woff2$/, async (route) => {
    await fontsMayFinish;
    await route.fallback();
  });
  const { scroller, gap, send } = await openChat(page);
  const source = "Keep $x+y$ beside the original line";
  const following = identity("root", "following-math-item");
  send({ type: "assistant_delta", content: source });
  send({ type: "assistant_delta", content: "Following native output\n".repeat(12), runtime_metadata: following });
  const live = scroller.locator(".msg-streaming-text").filter({ hasText: "beside the original line" });
  await expect(live).toBeInViewport();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await selectLiveWords(live, /x(?=\+y)/);
  send({ type: "assistant_text", seq: 41, content: source });
  await expect(live).toHaveCount(0);
  await expect(scroller.locator(".katex-html")).toBeInViewport();
  await expect.poll(() => page.evaluate(() => document.fonts.status)).toBe("loading");
  await expect.poll(() => page.evaluate(() => window.getSelection()?.toString())).toBe("x");
  const latest = "New reply while math fonts load";
  send({ type: "assistant_delta", content: "\n".repeat(4) + latest, runtime_metadata: following });
  const tail = scroller.locator(".msg-streaming-text").filter({ hasText: latest });
  await expect(tail).toHaveCount(1);
  await expect.poll(() => textInScrollport(tail, latest)).toBe(false);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toBeVisible();
  await jump.click();
  await expect.poll(() => textInScrollport(tail, latest)).toBe(true);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  releaseFonts();
  await page.evaluate(async () => { await document.fonts.ready; });
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await expect.poll(() => textInScrollport(tail, latest)).toBe(true);
  expect(await page.evaluate(() => window.getSelection()?.toString())).toBe("");
});

test("saving a capped native preview preserves its selected prefix and offers return for the unseen tail", async ({ page }) => {
  const { scroller, gap, send } = await openChat(page);
  const runtime_metadata = identity("root", "capped-root");
  const content = Array.from({ length: 240 }, (_, index) =>
    `Block ${String(index).padStart(3, "0")} holds a unique marker and enough words to reach the preview limit.`).join("\n\n");
  send({ type: "assistant_delta", content, runtime_metadata });
  const live = scroller.locator(".msg-streaming-text");
  await expect(live).toHaveText(/…$/);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  const selected = await selectLiveWords(live, /Block \d{3}/);
  send({ type: "assistant_text", seq: 41, content, runtime_metadata });
  await expect(live).toHaveCount(0);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toBeVisible();
  await expect.poll(() => page.evaluate(() => window.getSelection()?.toString())).toBe(selected.text);
  await jump.click();
  await expect(scroller.getByText(/Block 239 holds/)).toBeInViewport();
});

test("footer spacing and saving an already seen live reply do not offer a return", async ({ page }) => {
  const { scroller, gap, send } = await openChat(page, 4);
  const paragraph = scroller.getByText("Saved row 4", { exact: true });
  await paragraph.evaluate((element) => window.getSelection()!.selectAllChildren(element));
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  const live = scroller.locator(".msg-streaming-text");
  send({ type: "assistant_delta", content: "Short readable reply" });
  await expect(live).toBeInViewport({ ratio: 1 });
  const view = page.viewportSize()!;
  const slack = await live.evaluate((body) => {
    return body.closest(".chat-messages")!.getBoundingClientRect().bottom - body.getBoundingClientRect().bottom;
  });
  expect(slack).toBeGreaterThan(20);
  await page.setViewportSize({ width: view.width, height: view.height - Math.floor(slack) + 2 });
  await expect.poll(gap).toBeGreaterThan(2);
  send({ type: "assistant_delta", content: "!" });
  await expect(live).toHaveText("Short readable reply!");
  await expect(live).toBeInViewport({ ratio: 1 });
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);

  // Moving the scrollport edge by resize is a layout change. Saving the
  // text now outside it must not recreate an output notification.
  await page.setViewportSize({ width: view.width, height: view.height - Math.floor(slack) - 28 });
  await expect(live).not.toBeInViewport();
  for (let repeat = 0; repeat < 2; repeat++) send({ type: "assistant_text", seq: 5, content: "Short readable reply!" });
  await expect(live).toHaveCount(0);
  await expect(scroller.locator('[data-message-key="message:5"] .msg-content')).toHaveText("Short readable reply!");
  await observeFrames(scroller);
  await expect(scroller.getByText("Short readable reply!", { exact: true })).toHaveCount(1);
  await expect(jump).toHaveCount(0);
  expect(await page.evaluate(() => window.getSelection()?.toString())).toBe("Saved row 4");
});

test("Markdown completion only measures the visible added source span", async ({ page }) => {
  await page.setViewportSize({ width: 1150, height: 450 });
  const { scroller, gap, send } = await openChat(page);
  const preview = "**Previously read formatting** " + "Words that already belong to this reply. ".repeat(38) + "\n\nTail";
  send({ type: "assistant_delta", content: preview });
  await expect(scroller.locator(".msg-streaming-text")).toContainText("Tail");
  await expect.poll(gap).toBeLessThanOrEqual(2);
  const history = scroller.getByText("Saved row 40", { exact: true });
  await history.evaluate((body) => window.getSelection()!.selectAllChildren(body));
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);

  send({ type: "assistant_text", seq: 41, content: preview + " has a readable addition." });
  await expect(scroller.getByText("Tail has a readable addition.", { exact: true })).toBeInViewport({ ratio: 1 });
  await expect(scroller.getByText("Previously read formatting", { exact: true })).not.toBeInViewport();
  await observeFrames(scroller);
  expect(await page.evaluate(() => window.getSelection()?.toString())).toBe("Saved row 40");
  await expect(jump).toHaveCount(0);
});

test("decoded Markdown entities in offscreen added text offer a return", async ({ page }) => {
  const { scroller, send } = await openChat(page);
  const paragraph = scroller.getByText("Saved row 40", { exact: true });
  await paragraph.evaluate((body) => window.getSelection()!.selectAllChildren(body));
  send({ type: "assistant_delta", content: "Old &amp;" });
  await expect(scroller.locator(".msg-streaming-text")).toHaveText("Old &amp;");
  send({ type: "assistant_text", seq: 41, content: "Old &amp;" + " &copy;".repeat(1_000) + " &reg;" });
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toBeVisible();
  await jump.click();
  await expect.poll(() => scroller.locator('[data-message-key="message:41"] .msg-content p').evaluate((body) => {
    const text = body.firstChild!;
    const range = document.createRange();
    range.setStart(text, text.textContent!.lastIndexOf("®"));
    range.setEnd(text, text.textContent!.length);
    return range.getBoundingClientRect().bottom <= body.closest(".chat-messages")!.getBoundingClientRect().bottom;
  })).toBe(true);
});

for (const outside of [false, true]) {
test(`a saved inline formula ${outside ? "beyond" : "inside"} the viewport ${outside ? "offers" : "omits"} the return`, async ({ page }) => {
  const { scroller, send } = await openChat(page, 4);
  const old = "Text that has already been read";
  await scroller.getByText("Saved row 4", { exact: true }).evaluate((body) => window.getSelection()!.selectAllChildren(body));
  send({ type: "assistant_delta", content: old });
  const live = scroller.locator(".msg-streaming-text");
  await expect(live).toHaveText(old);
  await expect(live).toBeInViewport({ ratio: 1 });
  if (outside) {
    const view = page.viewportSize()!;
    const slack = await live.evaluate((body) => body.closest(".chat-messages")!.getBoundingClientRect().bottom - body.getBoundingClientRect().top);
    await page.setViewportSize({ width: view.width, height: view.height - Math.floor(slack) - 8 });
    await expect(live).not.toBeInViewport();
  }
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);
  send({ type: "assistant_text", seq: 5, content: old + " $x + y = 42$" });
  const formula = scroller.locator(".katex-html");
  await expect(formula).toHaveCount(1);
  if (outside) {
    await expect(formula).not.toBeInViewport();
    await expect(jump).toBeVisible();
    await jump.click();
  }
  await expect(formula).toBeInViewport({ ratio: 1 });
  await expect(jump).toHaveCount(0);
});
}

for (const graphic of [false, true]) {
test(`offscreen ${graphic ? "painted math rule offers" : "transparent math spacer omits"} the return`, async ({ page }) => {
  const { scroller, send } = await openChat(page, 4);
  const old = "Text that has already been read";
  await scroller.getByText("Saved row 4", { exact: true }).evaluate((body) => window.getSelection()!.selectAllChildren(body));
  send({ type: "assistant_delta", content: old });
  const live = scroller.locator(".msg-streaming-text");
  await expect(live).toHaveText(old);
  await expect(live).toBeInViewport({ ratio: 1 });
  const view = page.viewportSize()!;
  const slack = await live.evaluate((body) => body.closest(".chat-messages")!.getBoundingClientRect().bottom - body.getBoundingClientRect().top);
  await page.setViewportSize({ width: view.width, height: view.height - Math.floor(slack) - 8 });
  await expect(live).not.toBeInViewport();
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);
  send({ type: "assistant_text", seq: 5, content: old + (graphic ? " $\\rule{25mm}{2mm}$" : " $\\phantom{hidden}$") });
  const formula = scroller.locator(".katex-html");
  await expect(formula).toHaveCount(1);
  await expect(formula).not.toBeInViewport();
  if (graphic) {
    const stroke = formula.locator(".katex-rule");
    expect(await stroke.evaluate((element) => Number.parseFloat(getComputedStyle(element).borderTopWidth))).toBeGreaterThan(0);
    await expect(jump).toBeVisible();
    await jump.click();
    await expect(stroke).toBeInViewport({ ratio: 1 });
  } else {
    await observeFrames(scroller);
    const colors = await formula.evaluate((element) => [...element.querySelectorAll<HTMLElement>("span")]
      .filter((child) => child.firstChild instanceof Text && child.textContent?.trim()).map((child) => getComputedStyle(child).color));
    expect(colors.length).toBeGreaterThan(0);
    expect(new Set(colors)).toEqual(new Set(["rgba(0, 0, 0, 0)"]));
    await expect(jump).toHaveCount(0);
  }
});
}

for (const mounted of [true, false]) {
for (const painted of [true, false]) {
test(`a ${mounted ? "mounted" : "unmounted"} ${painted ? "stylesheet formula stroke offers" : "zero-width formula omits"} the return`, async ({ page }) => {
  const { scroller, gap, send } = await openChat(page, 4);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  const old = "Text that has already been read";
  if (mounted) {
    await scroller.getByText("Saved row 4", { exact: true }).evaluate((body) => window.getSelection()!.selectAllChildren(body));
    send({ type: "assistant_delta", content: old });
    const live = scroller.locator(".msg-streaming-text");
    await expect(live).toBeInViewport({ ratio: 1 });
    const view = page.viewportSize()!;
    const slack = await live.evaluate((body) => body.closest(".chat-messages")!.getBoundingClientRect().bottom - body.getBoundingClientRect().top);
    await page.setViewportSize({ width: view.width, height: view.height - Math.floor(slack) - 8 });
    await expect(live).not.toBeInViewport();
  } else {
    const reference = "/api/sessions/follow-output/messages/5";
    await mockChatGet(page, `${reference}?view=browser`, (route) => route.fulfill({ json: {
      role: "assistant", type: "text", seq: 5, content: "Expanded paragraph.\n\n".repeat(55),
    } }));
    send({ type: "assistant_text", seq: 5, content: "Long reply preview", body_state: "preview", detail_ref: reference });
    await scroller.getByRole("button", { name: "View full message" }).click();
    await expect.poll(gap).toBeGreaterThan(500);
  }
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  const expression = painted ? String.raw`$\text{\sout{\phantom{x}}}$` : String.raw`$\rule{0mm}{2mm}$`;
  send({ type: "assistant_text", seq: mounted ? 5 : 6, content: mounted ? `${old} ${expression}` : expression });
  const stroke = scroller.locator(painted ? ".katex-sout" : ".katex-rule");
  if (mounted) {
    await expect(stroke).toHaveCount(1);
    await expect(stroke).not.toBeInViewport();
  } else {
    await observeFrames(scroller);
    await expect(stroke).toHaveCount(0);
  }
  if (painted) {
    await expect(jump).toBeVisible();
    await jump.click();
    await expect(stroke).toBeInViewport({ ratio: 1 });
    expect(await stroke.evaluate((node) => parseFloat(getComputedStyle(node).borderBottomWidth))).toBeGreaterThan(0);
  } else {
    await observeFrames(scroller);
    await expect(jump).toHaveCount(0);
    if (!mounted) await scroller.evaluate((element) => { element.scrollTop = element.scrollHeight; });
    await expect.poll(() => stroke.evaluate((node) => node.getBoundingClientRect().width)).toBe(0);
  }
});
}
}

test("an unmounted empty Markdown image does not offer a return", async ({ page }) => {
  const { scroller, gap, send } = await openChat(page, 4);
  const reference = "/api/sessions/follow-output/messages/5";
  await mockChatGet(page, `${reference}?view=browser`, (route) => route.fulfill({ json: {
    role: "assistant", type: "text", seq: 5, content: "Reading a long reply.\n\n".repeat(55),
  } }));
  send({ type: "assistant_text", seq: 5, content: "Long reply preview", body_state: "preview", detail_ref: reference });
  await scroller.getByRole("button", { name: "View full message" }).click();
  await expect.poll(gap).toBeGreaterThan(500);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);
  send({ type: "assistant_text", seq: 6, content: "![]()" });
  await observeFrames(scroller);
  await expect(scroller.locator('[data-message-key="message:6"]')).toHaveCount(0);
  await expect(jump).toHaveCount(0);
  send({ type: "assistant_text", seq: 7, content: "A readable line" });
  await expect(jump).toBeVisible();
});

async function expectToolPreviewSuffixClipped(preview: Locator) {
  await expect(preview).toContainText("Clipped");
  expect(await preview.evaluate((element) => {
    const suffix = document.createRange();
    const text = element.firstChild!;
    suffix.setStart(text, text.textContent!.indexOf("Clipped"));
    suffix.setEnd(text, text.textContent!.length);
    const bounds = suffix.getBoundingClientRect();
    return bounds.width > 0 && bounds.left >= element.getBoundingClientRect().right;
  })).toBe(true);
}

function toolReturnResult(kind: "preview" | "error" | "image", seq: number) {
  const output = kind === "preview" ? "Readable tool text" : "";
  const savedPath = "/tmp/generated-image.png";
  return {
    text: kind === "preview" ? output : kind === "error" ? "Error" : savedPath,
    event: { type: "tool_result", seq, output,
      ...(kind === "error" ? { is_error: true } : {}),
      ...(kind === "image" ? {
        runtime_metadata: identity("root", "image"),
        tool_input: { native_item: { type: "imageGeneration", status: "completed", savedPath } },
      } : {}),
    },
  };
}

for (const kind of ["root reply", "first helper answer", "tool result", "tool error", "tool image"] as const) {
test(`a new saved ${kind} outside the mounted rows offers a return`, async ({ page }) => {
  const { scroller, gap, send } = await openChat(page, 4);
  if (kind === "tool result") {
    await page.addStyleTag({ content: ".msg-tool-result .tool-preview { max-width: 19.5ch }" });
  }
  const reference = "/api/sessions/follow-output/messages/5";
  await mockChatGet(page, `${reference}?view=browser`, (route) => route.fulfill({ json: {
    role: "assistant", type: "text", seq: 5,
    content: Array.from({ length: 55 }, (_, index) => `Expanded paragraph ${index + 1}`).join("\n\n"),
  } }));
  send({ type: "assistant_text", seq: 5, content: "Preview of the long reply", body_state: "preview", detail_ref: reference });
  await scroller.getByRole("button", { name: "View full message" }).click();
  const paragraph = scroller.getByText("Expanded paragraph 1", { exact: true });
  await expect(paragraph).toBeInViewport({ ratio: 1 });
  await expect.poll(gap).toBeGreaterThan(500);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  const movement = await trackTop(paragraph);
  const tool = kind === "tool result" ? toolReturnResult("preview", 11) :
    kind === "tool error" ? toolReturnResult("error", 7) : kind === "tool image" ? toolReturnResult("image", 7) : undefined;
  const response = tool?.text ?? "Newly saved response at the end";
  const reply = scroller.getByText(response, { exact: true });
  send({ type: "assistant_text", seq: 6, content: "[reference]: https://example.invalid" });
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  if (kind === "tool result") {
    for (const [index, output] of [" ".repeat(120) + "Beyond the preview character limit",
      "\u00a0".repeat(18) + "Clipped", "\u200b\u00a0\u200b", "\u2800"].entries()) {
      const seq = 7 + index;
      send({ type: "tool_result", seq, output });
      await observeFrames(scroller);
      await expect(scroller.locator(`[data-message-key="message:${seq}"]`)).toHaveCount(0);
      await expect(jump).toHaveCount(0);
    }
  }
  if (tool) send(tool.event);
  else send({ type: "assistant_text", seq: 7, content: response,
    ...(kind === "first helper answer" ? { runtime_metadata: identity("new-helper", "answer") } : {}) });
  await expect(jump).toBeVisible();
  await expect(reply).toHaveCount(0);
  expect(await movement.evaluate((tracker) => tracker.stop())).toBeLessThanOrEqual(2);
  await movement.dispose();
  await jump.click();
  await expect(reply).toBeInViewport({ ratio: 1 });
  await expect.poll(gap).toBeLessThanOrEqual(2);
  if (kind === "tool result") {
    const limited = scroller.locator('[data-message-key="message:7"] .tool-preview');
    const clipped = scroller.locator('[data-message-key="message:8"] .tool-preview');
    await expect(limited).toHaveText("");
    await expect(clipped).toBeInViewport({ ratio: 1 });
    const remainingCells = await clipped.evaluate((element) => {
      const text = element.firstChild!;
      const start = text.textContent!.indexOf("Clipped");
      const glyph = document.createRange();
      glyph.setStart(text, start);
      glyph.setEnd(text, start + 1);
      const bounds = glyph.getBoundingClientRect();
      return (element.getBoundingClientRect().right - bounds.left) / bounds.width;
    });
    expect(remainingCells).toBeGreaterThanOrEqual(1);
    expect(remainingCells).toBeLessThan(2);
    const paint = await clipped.screenshot();
    await clipped.evaluate((element) => {
      const text = element.firstChild as Text;
      text.data = text.data.replace("Clipped", "Xlipped");
    });
    expect(paint.equals(await clipped.screenshot())).toBe(true);
  }
});
}

for (const width of [320, 720]) {
test(`folded tools keep one line and selectable original arguments in chat and helper details at ${width}px`, async ({ page }) => {
  const command = "echo " + "a".repeat(450) + "\necho original-end";
  const path = "/working/" + "folder/".repeat(80) + "saved-end";
  const custom = "mcp__" + "custom".repeat(42);
  const fileInput = (threadId: string) => ({ threadId, turnId: "turn", item: {
    id: "change", type: "fileChange", status: "inProgress",
    changes: [{ path, kind: { type: "add" }, diff: "file contents" }],
  } });
  const calls = (seq: number, thread: string): Message[] => [
    { role: "assistant", type: "tool_use", seq, tool_name: "Bash", tool_input: { command },
      runtime_metadata: { ...identity(thread, "command"), tool_call_id: "command" } },
    { role: "assistant", type: "tool_use", seq: seq + 1, tool_name: custom, tool_input: { file_path: path },
      runtime_metadata: { ...identity(thread, "path"), tool_call_id: "path" } },
    { role: "assistant", type: "tool_use", seq: seq + 2, tool_name: "fileChange", tool_input: fileInput(thread),
      runtime_metadata: { ...identity(thread, "change"), tool_call_id: "change" } },
  ];
  const messages: Message[] = [...calls(1, "root"), { role: "system", type: "native_subagent", seq: 4,
    runtime_metadata: helper.runtime_metadata, tool_input: helper }, ...calls(5, "helper")];
  const { scroller } = await openChat(page, { messages, next_message_seq: 8, oldest_loaded_seq: 1, has_more_messages: false });
  await mockChatGet(page, "/api/sessions/follow-output/native-details/4?view=browser", route => route.fulfill({ json: {
    anchor_seq: 4, child: helper, availability: "available", messages: calls(5, "helper"), next_after_seq: 7, has_more: false,
  } }));
  await page.setViewportSize({ width, height: 850 });
  const verify = async (parent: Locator, thread: string) => {
    const bash = parent.getByRole("button", { name: /^Bash/ });
    const file = parent.getByRole("button", { name: /^mcp__custom/ });
    const change = parent.getByRole("button", { name: /^fileChange/ });
    await expect(bash).toBeVisible();
    await expect(file).toBeVisible();
    await expect(parent.getByText(/original-end|saved-end/)).toHaveCount(0);
    await expect(change.locator("code")).toHaveText(path.slice(0, 120));
    await expect(bash).not.toContainText("echo");
    for (const button of [file, change]) {
      const geometry = await button.evaluate(element => {
        const name = element.querySelector<HTMLElement>(".tool-name")!;
        const preview = element.querySelector("code")!;
        const lines = (node: HTMLElement) => Math.round(node.clientHeight / parseFloat(getComputedStyle(node).lineHeight));
        return { icons: [...element.querySelectorAll("svg")].map(icon => icon.getBoundingClientRect().width),
          lines: [lines(name), lines(preview)], nameClipped: name.scrollWidth > name.clientWidth,
          clipped: preview.scrollWidth > preview.clientWidth, overflow: element.scrollWidth > element.clientWidth };
      });
      expect(geometry).toEqual({ icons: [14, 14], lines: [1, 1], nameClipped: button === file, clipped: true, overflow: false });
    }
    await bash.click();
    const body = parent.locator("pre").filter({ hasText: "original-end" });
    await expect(body).toBeVisible();
    expect(await body.evaluate(element => {
      const selection = window.getSelection()!;
      selection.selectAllChildren(element);
      const original = selection.toString();
      selection.removeAllRanges();
      return { original, wrapped: element.scrollHeight > 3 * parseFloat(getComputedStyle(element).lineHeight),
        overflow: element.scrollWidth > element.clientWidth };
    })).toEqual({ original: command, wrapped: true, overflow: false });
    await bash.click();
    await file.click();
    const args = parent.locator("pre").filter({ hasText: "saved-end" });
    await expect(args).toHaveText(JSON.stringify({ file_path: path }, null, 2));
    expect(await args.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
    await file.click();
    await change.click();
    await expect(args).toHaveText(JSON.stringify(fileInput(thread), null, 2));
    expect(await args.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
    await change.click();
    expect(await scroller.evaluate(element => element.scrollWidth <= element.clientWidth)).toBe(true);
  };
  await verify(scroller, "root");
  await scroller.locator(".subagent-card").getByRole("button").click();
  await scroller.getByText("View saved log").click();
  await verify(scroller.getByRole("region", { name: "Saved helper details" }), "helper");
});
}

for (const width of [390, 1280]) {
  test(`500 command steps expand into virtual rows without bulk detail reads at ${width}px`, async ({ page }) => {
    const messages: Message[] = [];
    const prefix = "/api/sessions/follow-output/messages/";
    for (let i = 0; i < 500; i++) {
      const id = `command-${i}`;
      const runtime_metadata = { ...identity("root", id), tool_call_id: id };
      messages.push({ seq: i*2, type: "tool_use", role: "assistant", tool_name: "Bash", runtime_metadata,
        tool_input: { command: `echo secret-argument-${i}\necho more` } });
      messages.push({ seq: i*2+1, type: "tool_result", role: "tool", tool_name: "Bash", runtime_metadata,
        is_error: false, content: "preview", body_state: "preview", detail_ref: prefix + (i*2+1),
        tool_input: { native_item: { id, type: "commandExecution", exitCode: 0, status: "completed" } } });
    }
    await page.setViewportSize({ width, height: 760 });
    const reads: string[] = [];
    page.on("request", request => {
      const path = new URL(request.url()).pathname;
      if (path.startsWith(prefix)) reads.push(path);
    });
    const { scroller } = await openChat(page, { messages, oldest_loaded_seq: 0, next_message_seq: 1000,
      has_more_messages: false, active_attempt: null });
    await mockChatGet(page, prefix + "1?view=browser", route => route.fulfill({ json: {
      ...messages[1], body_state: "inline", content: "Saved output for the first command",
    } }));
    const group = scroller.getByRole("button", { name: "Ran 500 commands" });
    await expect(group).toBeInViewport();
    expect((await group.boundingBox())!.height).toBe(width === 390 ? 44 : 30);
    await group.press("Enter");
    const members = scroller.getByRole("button", { name: "Bash", exact: true });
    await expect(members.first()).toBeInViewport();
    await observeFrames(scroller);
    expect(await members.count()).toBeLessThan(100);
    expect(await scroller.evaluate(el => el.scrollHeight)).toBeGreaterThan(12000);
    expect(reads).toEqual([]);
    await expect(scroller).not.toContainText("secret-argument");
    await members.first().press("Space");
    await expect(scroller.getByText("Saved output for the first command")).toBeVisible();
    expect(reads).toEqual([prefix + "1"]);
    expect(await scroller.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true);
    await group.press("Space");
    await expect(group).toBeFocused();
    await expect(members).toHaveCount(0);
  });
}

for (const mounted of [true, false]) for (const expanded of [true, false]) {
test(`paused step output follows the ${expanded ? "open" : "closed"} reader when ${mounted ? "mounted" : "virtual"}`, async ({ page }) => {
  const { scroller, gap, send } = await openChat(page, 4, [], { backend: "claude-code" });
  const reference = "/api/sessions/follow-output/messages/5";
  await mockChatGet(page, `${reference}?view=browser`, route => route.fulfill({ json: {
    role: "assistant", type: "text", seq: 5, content: "Earlier output.\n\n".repeat(mounted ? 15 : 55),
  } }));
  send({ type: "assistant_text", seq: 5, content: "Preview", body_state: "preview", detail_ref: reference });
  const start = (seq: number) => {
    const common = { runtime_metadata: savedRead(seq)[0].runtime_metadata, tool_use_id: `read-${seq}`, tool: "Read" };
    send({ ...common, type: "tool_use", seq, input: { file_path: `/notes/${seq}` } });
    return (error: boolean) => send({ ...common, type: "tool_result", seq: seq + 1, is_error: error,
      output: error ? "Missing file" : "Newly saved output" });
  };
  const settle = start(6);
  const step = scroller.getByRole("button", { name: /Read.*notes\/6/ });
  await expect(step).toBeInViewport();
  if (expanded) await step.click();
  await scroller.getByRole("button", { name: "View full message" }).click();
  await expect.poll(gap).toBeGreaterThan(mounted ? 20 : 500);
  await expect(step).toHaveCount(mounted ? 1 : 0);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);
  settle(false);
  await observeFrames(scroller);
  if (!expanded) {
    await expect(jump).toHaveCount(0);
    start(8)(false);
    await observeFrames(scroller);
    await expect(jump).toHaveCount(0);
    start(10)(true);
  }
  await expect(jump).toBeVisible();
  await jump.click();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  if (expanded) await expect(scroller.getByText("Newly saved output")).toBeInViewport();
  else {
    await expect(scroller.getByRole("button", { name: "Read 2" })).toHaveAttribute("aria-expanded", "false");
    await expect(scroller.getByText("Missing file")).toBeInViewport();
  }
});
}

for (const mounted of [true, false]) {
test(`a successful zero exit alone offers no return for a ${mounted ? "mounted" : "virtual"} command`, async ({ page }) => {
  const { scroller, gap, send } = await openChat(page, 4);
  if (mounted) {
    const last = scroller.getByText("Saved row 4", { exact: true });
    const slack = await last.evaluate(element => {
      window.getSelection()!.selectAllChildren(element);
      const row = element.closest("[data-message-key]")!;
      return element.closest(".chat-messages")!.getBoundingClientRect().bottom - row.getBoundingClientRect().bottom;
    });
    const viewport = page.viewportSize()!;
    await page.setViewportSize({ ...viewport, height: viewport.height - Math.floor(slack) });
  } else {
    const reference = "/api/sessions/follow-output/messages/5";
    await mockChatGet(page, `${reference}?view=browser`, route => route.fulfill({ json: {
      role: "assistant", type: "text", seq: 5, content: "Reading earlier output.\n\n".repeat(55),
    } }));
    send({ type: "assistant_text", seq: 5, content: "Preview", body_state: "preview", detail_ref: reference });
    await scroller.getByRole("button", { name: "View full message" }).click();
    await expect.poll(gap).toBeGreaterThan(500);
  }
  const call = { tool_use_id: "command", runtime_metadata: { request_id: "request", attempt_id: "attempt",
    tool_call_id: "cmd", record: { version: 1, source: { kind: "acp", root_session_id: "root", session_id: "root" } } } };
  let seq = mounted ? 5 : 6;
  send({ ...call, type: "tool_use", tool: "run_command", input: { CommandLine: "true" }, seq: seq++ });
  const patch = (exit_code: number) => send({ ...call, type: "tool_patch", seq: seq++,
    content: { mode: "update", raw_output: { exit_code } } });
  patch(0);
  send({ ...call, type: "tool_result", tool: "run_command", seq: seq++, output: "", is_error: false,
    tool_input: { acp_output: "raw_output", _acp: { version: 1, status: "completed" } } });
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  const result = scroller.locator(".msg-tool-result");
  await observeFrames(scroller);
  await expect(result).toHaveCount(mounted ? 1 : 0);
  if (mounted) await expect(result).not.toContainText("Exit 0");
  await expect(jump).toHaveCount(0);
  patch(7);
  await expect(jump).toBeVisible();
  await jump.click();
  await expect(result).toContainText("Exit 7");
  await expect(result).toBeInViewport();
});
}

for (const kind of ["preview", "error", "image"] as const) {
test(`mounted tool result can offer a return for its ${kind}`, async ({ page }) => {
  await page.setViewportSize({ width: 900, height: 720 });
  const { scroller, send } = await openChat(page, 4);
  const last = scroller.getByText("Saved row 4", { exact: true });
  await last.evaluate((element) => window.getSelection()!.selectAllChildren(element));
  const slack = await last.evaluate((element) => {
    const row = element.closest("[data-message-key]")!;
    return element.closest(".chat-messages")!.getBoundingClientRect().bottom - row.getBoundingClientRect().bottom;
  });
  await page.setViewportSize({ width: 900, height: 720 - Math.floor(slack) });
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  const row = (seq: number) => scroller.locator(`[data-message-key="message:${seq}"]`);
  const clipped = row(5).locator(".tool-preview");
  send({ type: "tool_result", seq: 5, output: "\u00a0".repeat(110) + "Clipped" });
  await expect(clipped).toBeAttached();
  await expect(clipped).not.toBeInViewport();
  await expectToolPreviewSuffixClipped(clipped);
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);

  for (const [index, output] of ["\u200b\u00a0\u200b", "\u2800"].entries()) {
    const seq = 6 + index;
    send({ type: "tool_result", seq, output });
    const preview = row(seq).locator(".tool-preview");
    await expect(preview).toBeAttached();
    await expect(preview).not.toBeInViewport();
    await observeFrames(scroller);
    await expect(jump).toHaveCount(0);
  }

  const tool = toolReturnResult(kind, 8);
  send(tool.event);
  const readable = row(8).getByText(tool.text, { exact: true });
  await expect(readable).toBeAttached();
  await expect(readable).not.toBeInViewport();
  await expect(jump).toBeVisible();
  await jump.click();
  await expect(readable).toBeInViewport({ ratio: 1 });
});
}

for (const { source, stationaryWheel } of [
  { source: "live", stationaryWheel: false },
  { source: "saved", stationaryWheel: false },
  { source: "live", stationaryWheel: true },
] as const) {
test(`an unmounted existing helper offers a return for a short ${source} continuation${stationaryWheel ? " during a zero-distance wheel" : ""}`, async ({ page }) => {
  const { scroller, gap, send } = await openChat(page, 4);
  const reference = "/api/sessions/follow-output/messages/5";
  await mockChatGet(page, `${reference}?view=browser`, (route) => route.fulfill({ json: {
    role: "assistant", type: "text", seq: 5,
    content: "Expanded content shifts the helper outside the mounted range.\n\n".repeat(55),
  } }));
  send({ type: "assistant_text", seq: 5, content: "Short preview", body_state: "preview", detail_ref: reference });
  send({ type: "assistant_text", seq: 6, content: "Short first answer.", runtime_metadata: identity("new-helper", "first") });
  const answer = scroller.locator(".subagent-summary");
  await expect(answer).toBeInViewport();
  await scroller.getByRole("button", { name: "View full message" }).click();
  await expect.poll(gap).toBeGreaterThan(500);
  await expect(answer).toHaveCount(0);
  await observeFrames(scroller);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);
  const continuation = { content: "Short continuation.", runtime_metadata: identity("new-helper", "second") };
  if (stationaryWheel) {
    await scroller.hover();
    const scrollTop = () => scroller.evaluate((viewport) => viewport.scrollTop);
    const readingTop = await scrollTop();
    const wheel = await scroller.evaluateHandle((viewport) => {
      let observed: { trusted: boolean; cancelable: boolean } | undefined;
      const read = (event: Event) => { observed = { trusted: event.isTrusted, cancelable: event.cancelable }; };
      viewport.addEventListener("wheel", read, { passive: false, once: true });
      return { observed: () => observed, stop: () => viewport.removeEventListener("wheel", read) };
    });
    const gate = await holdAnimationFrames(page);
    try {
      expect(await gate.evaluate((frames) => frames.count())).toBe(0);
      send({ type: "assistant_delta", ...continuation });
      await expect.poll(() => gate.evaluate((frames) => frames.count())).toBeGreaterThan(0);
      await page.mouse.wheel(0, 0.1);
      await expect.poll(() => wheel.evaluate((event) => event.observed())).toEqual({ trusted: true, cancelable: true });
    } finally {
      await gate.evaluate((frames) => frames.release());
      await gate.dispose();
      await wheel.evaluate((event) => event.stop());
      await wheel.dispose();
    }
    await observeScrollPosition(scroller, readingTop, 0);
  } else if (source === "live") send({ type: "assistant_delta", ...continuation });
  else send({ type: "assistant_text", seq: 7, ...continuation });
  await expect(jump).toBeVisible();
  await expect(answer).toHaveCount(0);
  await jump.click();
  await expect(answer).toHaveText("Short continuation.");
  await expect(answer).toBeInViewport({ ratio: 1 });
});
}

test("an open helper still counts output beyond the summary when virtualized", async ({ page }) => {
  const { scroller, gap, send } = await openChat(page, 4);
  const reference = "/api/sessions/follow-output/messages/5";
  await mockChatGet(page, `${reference}?view=browser`, route => route.fulfill({ json: {
    role: "assistant", type: "text", seq: 5, content: "Reading earlier output.\n\n".repeat(55),
  } }));
  send({ type: "assistant_text", seq: 5, content: "Preview", body_state: "preview", detail_ref: reference });
  send({ type: "subagent", ...helper, seq: 6 });
  const runtime_metadata = helper.runtime_metadata;
  send({ type: "assistant_delta", content: "First line\nSecond line\nThird line", runtime_metadata });
  const toggle = scroller.locator(".subagent-summary-row");
  await toggle.click();
  await expect(scroller.getByText(/Third line/)).toBeVisible();
  await scroller.getByRole("button", { name: "View full message" }).click();
  await expect.poll(gap).toBeGreaterThan(500);
  await expect(toggle).toHaveCount(0);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);
  send({ type: "assistant_delta", content: "\nFourth line", runtime_metadata });
  await expect(jump).toBeVisible();
  await jump.click();
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await expect(scroller.getByText(/Fourth line/)).toBeInViewport();
});

test("a virtualized saved log offers a return for a saved addition but not a hidden preview", async ({ page }) => {
  const { scroller, send } = await openChat(page, 4);
  const reference = "/api/sessions/follow-output/messages/5";
  await mockChatGet(page, `${reference}?view=browser`, route => route.fulfill({ json: {
    role: "assistant", type: "text", seq: 5, content: "Reading earlier output.\n\n".repeat(55),
  } }));
  const row = { role: "assistant", type: "text", seq: 7, content: "Saved item", runtime_metadata: identity("helper", "saved") };
  await mockChatGet(page, "/api/sessions/follow-output/native-details/6?view=browser", route => route.fulfill({ json: {
    anchor_seq: 6, child: helper, availability: "available", messages: [row], next_after_seq: 7, has_more: false,
  } }));
  send({ type: "assistant_text", seq: 5, content: "Preview", body_state: "preview", detail_ref: reference });
  send({ type: "subagent", ...helper, seq: 6 });
  send({ ...row, type: "assistant_text" });
  await scroller.locator(".subagent-summary-row").click();
  await scroller.getByText("View saved log").click();
  const history = scroller.getByLabel("Saved helper details");
  await expect(history.getByText("Saved item")).toBeVisible();
  await scroller.getByRole("button", { name: "View full message" }).click();
  await expect(history).toHaveCount(0);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);
  send({ type: "assistant_delta", content: "Only in summary", runtime_metadata: identity("helper", "preview") });
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  send({ type: "assistant_text", seq: 8, content: "Joined the log", runtime_metadata: identity("helper", "added") });
  await expect(jump).toBeVisible();
  await jump.click();
  await expect(history.getByText("Joined the log")).toBeInViewport();
  await expect(history.getByText("Only in summary")).toHaveCount(0);
});

test("a helper answer revealed by preview eviction stays readable without a return offer", async ({ page }) => {
  await mockHelperDetails(page, 5);
  const { scroller, gap, send } = await openChat(page, 4);
  const nextHelper = { ...helper, card_id: "next-helper-card", task_id: "next-helper", native_thread_id: "next-helper",
    runtime_metadata: identity("next-helper", "item"), name: "Next helper" };
  send({ type: "subagent", ...helper, seq: 5 });
  send({ type: "subagent", ...nextHelper, seq: 6 });
  send({ type: "assistant_delta", runtime_metadata: helper.runtime_metadata,
    content: "The oldest helper preview fills the viewport.\n".repeat(90) });
  const first = scroller.getByRole("button", { name: /^Helper Reading/ });
  const next = scroller.getByRole("button", { name: /^Next helper Reading/ });
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(scroller.locator(".subagent-summary")).toContainText("The oldest helper preview");
  await expect(next).toBeInViewport();
  await first.click();
  await expect.poll(gap).toBeGreaterThan(500);
  await expect(next).toHaveCount(0);
  const scrollTop = () => scroller.evaluate((element) => element.scrollTop);
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  const readingTop = await scrollTop();
  const movement = await trackTop(first);

  // Leave the oldest preview in the expanded card until the next helper
  // receives the 33rd item. The other previews have no projected card.
  for (let index = 0; index < 31; index++) {
    send({ type: "assistant_delta", runtime_metadata: identity("unobserved", `item-${index}`), content: "Preview" });
  }
  send({ type: "assistant_delta", runtime_metadata: nextHelper.runtime_metadata, content: "New answer in view" });
  await expect(scroller.getByText("New answer in view", { exact: true })).toBeInViewport({ ratio: 1 });
  await expect(scroller.getByText(/The oldest helper preview/)).toHaveCount(0);
  await observeScrollPosition(scroller, readingTop, 0);
  expect(await movement.evaluate((tracker) => tracker.stop())).toBeLessThanOrEqual(2);
  await movement.dispose();
  await expect(jump).toHaveCount(0);
});

test("reconnect fills new output around a previously seen sequence without moving the reader", async ({ page }) => {
  const { scroller, send, replaceOnReconnect } = await openChat(page, 4);
  const tool = "Tool detail open during reconnect";
  send({ type: "tool_result", seq: 5, output: tool });
  await scroller.locator(".msg-tool-result .tool-header").click();
  const reader = scroller.getByText(tool, { exact: true });
  await expect(reader).toBeInViewport();
  send({ type: "user_message", seq: 8, content: "Previously received from another tab" });
  await expect(scroller.getByText("Previously received from another tab", { exact: true })).toBeInViewport();
  const movement = await trackTop(reader);
  const rows: Message[] = Array.from({ length: 4 }, (_, index) => ({ role: "assistant", type: "text", seq: index + 1, content: `Saved row ${index + 1}` }));
  rows.push({ role: "tool", type: "tool_result", seq: 5, content: tool },
    { role: "assistant", type: "text", seq: 6, content: "New after reconnect.\n\n".repeat(22) },
    { role: "assistant", type: "text", seq: 7, content: "Recovered tail reply" },
    { role: "user", type: "text", seq: 8, content: "Previously received from another tab" });
  replaceOnReconnect({ messages: rows, next_message_seq: 9, oldest_loaded_seq: 1, has_more_messages: false });
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toBeVisible();
  await expect(reader).toBeInViewport();
  expect(await movement.evaluate((tracker) => tracker.stop())).toBeLessThanOrEqual(2);
  await movement.dispose();
  await jump.click();
  await expect(scroller.getByText("Recovered tail reply", { exact: true })).toBeInViewport({ ratio: 1 });
  await expect(scroller.getByText("Previously received from another tab", { exact: true })).toHaveCount(1);
});

test("a reconnect matches the cleared preview to its own saved reply among several additions", async ({ page }) => {
  const { scroller, send, replaceOnReconnect } = await openChat(page, 4);
  const tool = "Tool detail stays open";
  const earlier = "Earlier newly collected sentence";
  const alreadySeen = "Already seen preview before the reconnect";
  send({ type: "tool_result", seq: 5, output: tool });
  await scroller.locator(".msg-tool-result .tool-header").click();
  send({ type: "assistant_delta", content: alreadySeen });
  const live = scroller.getByText(alreadySeen, { exact: true });
  await expect(live).toBeInViewport({ ratio: 1 });
  const view = page.viewportSize()!;
  const slack = await live.evaluate((element) => element.closest(".chat-messages")!.getBoundingClientRect().bottom - element.getBoundingClientRect().bottom);
  await page.setViewportSize({ width: view.width, height: view.height - Math.floor(slack) + 12 });
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);
  const rows: Message[] = Array.from({ length: 4 }, (_, index) => ({ role: "assistant", type: "text", seq: index + 1, content: `Saved row ${index + 1}` }));
  rows.push({ role: "tool", type: "tool_result", seq: 5, content: tool },
    { role: "assistant", type: "text", seq: 6, content: earlier },
    { role: "assistant", type: "text", seq: 7, content: alreadySeen });
  replaceOnReconnect({ messages: rows, next_message_seq: 8, oldest_loaded_seq: 1, has_more_messages: false });
  await expect(scroller.getByText(earlier, { exact: true })).toBeInViewport({ ratio: 1 });
  await expect(live).not.toBeInViewport();
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
});

const hiddenBeforePreview: Message = { role: "assistant", type: "thinking", seq: 6, body_state: "inline" };
const visibleBeforePreview: Message = { role: "user", type: "text", seq: 6, content: "Visible before the preview started" };
for (const [history, earlier, completion] of [
  ["contiguous", undefined, 5],
  ["older gap", visibleBeforePreview, 7],
  ["hidden position after gap", hiddenBeforePreview, 7],
  ["replaced hidden position", hiddenBeforePreview, 6],
] as const) {
test(`reconnect preserves the first same-text completion and offers the unseen second occurrence (${history})`, async ({ page }) => {
  const { scroller, send, replaceOnReconnect } = await openChat(page, 4);
  const content = "Two distinct replies can have the same words.";
  if (earlier?.type === "thinking") {
    send({ ...projections.thinking.event, seq: earlier.seq });
  } else if (earlier) {
    send({ type: "user_message", seq: earlier.seq, content: earlier.content });
    await expect(scroller.getByText(earlier.content!, { exact: true })).toBeInViewport();
  }
  send({ type: "assistant_delta", content });
  const live = scroller.locator(".msg-streaming-text");
  await expect(live).toBeInViewport({ ratio: 1 });
  await selectLiveWords(live, /same words/);
  const size = page.viewportSize()!;
  const slack = await live.evaluate((element) => element.closest(".chat-messages")!.getBoundingClientRect().bottom - element.getBoundingClientRect().bottom);
  await page.setViewportSize({ width: size.width, height: size.height - Math.floor(slack) + 12 });
  const before = await page.evaluate(() => window.getSelection()!.getRangeAt(0).getBoundingClientRect().top);
  const messages: Message[] = Array.from({ length: 4 }, (_, index) => ({ role: "assistant", type: "text", seq: index + 1, content: `Saved row ${index + 1}` }));
  const reply = (seq: number): Message => ({ role: "assistant", type: "text", seq, content });
  if (earlier) {
    messages.push(reply(5));
    if (earlier.seq !== completion) messages.push(earlier);
  }
  messages.push(reply(completion), reply(completion + 1));
  replaceOnReconnect({ messages, next_message_seq: completion + 2, oldest_loaded_seq: 1, has_more_messages: false });
  await expect(scroller.getByText(content, { exact: true })).toHaveCount(earlier ? 3 : 2);
  await expectSavedSelection(scroller.locator(`[data-message-key="message:${completion}"] .msg-content`),
    { text: "same words", top: before });
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toBeVisible();
  await jump.click();
  await expect(scroller.locator(`[data-message-key="message:${completion + 1}"]`).getByText(content, { exact: true })).toBeInViewport({ ratio: 1 });
});
}

for (const grouped of [false, true]) {
test(`reconnect keeps the selected receipt in place when a missing wait arrives (${grouped ? "inside activity" : "unnamed receipt"})`, async ({ page }) => {
  const row = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `Row ${seq}` });
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "wait" };
  const call: Message = { role: "assistant", type: "tool_use", seq: 5, runtime_metadata, tool_name: "subagent:wait_agent" };
  const receipt: Message = { role: "tool", type: "tool_result", seq: 6, runtime_metadata, content: "Selected receipt",
    ...(grouped && { tool_name: call.tool_name }) };
  const prefix = [row(1), row(2), row(3), grouped ? { ...call, seq: 4,
    runtime_metadata: { ...runtime_metadata, tool_call_id: "previous" } } : row(4)];
  const tail = [receipt, ...Array.from({ length: 34 }, (_, i) => row(i + 7))];
  const snapshot = { messages: [...prefix, ...tail], next_message_seq: 41, oldest_loaded_seq: 1, has_more_messages: false };
  const { scroller, replaceOnReconnect } = await openChat(page, snapshot);
  await expect(scroller.getByText("Row 40")).toBeInViewport();
  await scroller.press("Home");
  const activity = scroller.getByRole("button", { name: /Assistant activity/ });
  if (grouped) await activity.click();
  const result = scroller.getByRole("button", { name: /Selected receipt/ });
  await result.click();
  const detail = scroller.locator(".tool-detail").filter({ hasText: "Selected receipt" });
  await expect(detail).toBeInViewport();
  await observeFrames(scroller);
  const selected = await selectLiveWords(detail, /Selected/);
  const node = await detail.evaluateHandle(() => document.getSelection()!.anchorNode!);
  replaceOnReconnect({ ...snapshot, messages: [...prefix, call, ...tail] });
  await expect(activity).toHaveText(`Assistant activity · ${grouped ? 3 : 2} records`);
  await expect(activity).toHaveAttribute("aria-expanded", "true");
  await expect(scroller.getByRole("button", { name: /Wait for assistants · Returned/ })).toHaveAttribute("aria-expanded", "true");
  await expectSavedSelection(detail, selected);
  expect(await node.evaluate(text => text.isConnected && document.getSelection()?.anchorNode === text)).toBe(true);
  await node.dispose();
});
}

test("reconnect can fill a gap above the passage the reader is on", async ({ page }) => {
  const { scroller, gap, send, replaceOnReconnect } = await openChat(page, 4);
  const readingText = Array.from({ length: 40 }, (_, index) => `Long reply paragraph ${index + 1}`).join("\n\n");
  const saved: Message = { role: "assistant", type: "text", seq: 8, content: readingText };
  send({ type: "assistant_text", seq: 8, content: readingText });
  await expect(scroller.getByText("Long reply paragraph 40", { exact: true })).toBeInViewport({ ratio: 1 });
  await scrollUpWithWheel(page, scroller, 300);
  await expect.poll(gap).toBeGreaterThan(240);
  const reader = scroller.getByText("Long reply paragraph 25", { exact: true });
  await expect(reader).toBeInViewport({ ratio: 1 });
  const offset = (await reader.boundingBox())!.y;
  const height = await scroller.evaluate((viewport) => viewport.scrollHeight);
  const rows: Message[] = Array.from({ length: 7 }, (_, index) => ({ role: "assistant", type: "text", seq: index + 1,
    content: index < 4 ? `Saved row ${index + 1}` : `Gap filled with reply ${index + 1}` }));
  replaceOnReconnect({ messages: [...rows, saved], next_message_seq: 9, oldest_loaded_seq: 1, has_more_messages: false });
  // Connection replaces the detail snapshot asynchronously, including rows
  // above the mounted range. The mounted saved passage must retain its offset.
  await expect.poll(() => scroller.evaluate((viewport) => viewport.scrollHeight)).toBeGreaterThan(height);
  await expect.poll(async () => Math.abs((await reader.boundingBox())!.y - offset)).toBeLessThanOrEqual(2);
  await observeFrames(scroller);
  await expect(reader).toBeInViewport({ ratio: 1 });
  expect(Math.abs((await reader.boundingBox())!.y - offset)).toBeLessThanOrEqual(2);
});

test("departed transcript selection and composer selection cannot pause the returning view", async ({ page }) => {
  const { scroller, send, session } = await openChat(page);
  const paragraph = scroller.getByText("Saved row 40", { exact: true });
  await paragraph.evaluate((element) => window.getSelection()!.selectAllChildren(element));
  expect(await page.evaluate(() => window.getSelection()?.toString())).toBe("Saved row 40");
  await page.getByRole("button", { name: /^Schedules/ }).evaluate((element) => (element as HTMLElement).click());
  await expect(scroller).toBeHidden();
  await page.locator(".session-item", { hasText: session.name }).evaluate((element) => (element as HTMLElement).click());
  await expect(scroller).toBeVisible();
  expect(await page.evaluate(() => window.getSelection()?.toString())).toBe("");
  const input = page.locator(".chat-input-bar textarea");
  await input.fill("Selected in the composer");
  await input.selectText();
  send({ type: "assistant_delta", content: "Output after returning.\n".repeat(24) + "Static Footer final marker" });
  await expectFooterMarkerInViewport(scroller);
  await expect(page.getByRole("button", { name: "Jump to latest", exact: true })).toHaveCount(0);
  expect(await input.evaluate((element) => (element as HTMLTextAreaElement).selectionEnd)).toBe(24);
});

for (const reading of [true, false]) {
test(`ordinary send and receipts preserve ${reading ? "history reading" : "latest following"}`, async ({ page }) => {
  const submissions: MockSubmission[] = [];
  const { scroller, gap, send } = await openChat(page, 40, [], { submit: (message) => submissions.push(message) });
  const input = page.locator(".chat-input-bar textarea");
  if (reading) {
    await scroller.hover();
    await page.mouse.wheel(0, -240);
    await expect(page.getByRole("button", { name: "Jump to latest" })).toBeVisible();
  }
  const reader = scroller.getByText("Saved row 30", { exact: true });
  if (reading) await expect(reader).toBeInViewport({ ratio: 1 });
  const movement = reading ? await trackTop(reader) : null;
  await input.fill(" ");
  await input.press("Enter");
  expect(submissions).toHaveLength(0);

  await input.fill("Rejected ordinary message");
  await input.press("Enter");
  await expect.poll(() => submissions.length).toBe(1);
  send({ type: "submission", client_request_id: submissions[0].client_request_id, accepted: false, message: "Message validation failed" });
  await expect(page.getByText("Message validation failed", { exact: true })).toBeVisible();
  if (!reading) await expect.poll(gap).toBeLessThanOrEqual(2);

  await input.fill("My ordinary message");
  await input.press("Enter");
  await expect.poll(() => submissions.map(({ content }) => content)).toEqual(["Rejected ordinary message", "My ordinary message"]);
  send({ type: "submission", client_request_id: submissions[1].client_request_id, accepted: true });
  send({ type: "user_message", seq: 41, content: "My ordinary message" });
  send({ type: "user_message", seq: 42, content: "Message from another tab" });
  send({ type: "user_message", seq: 42, content: "Message from another tab" });
  send({ type: "user_message", seq: 43, content: "A later message from the same connection" });
  const other = scroller.getByText("Message from another tab", { exact: true });
  if (movement) {
    await observeFrames(scroller);
    await expect(reader).toBeInViewport({ ratio: 1 });
    await expect(other).not.toBeInViewport();
    expect(await movement.evaluate((tracker) => tracker.stop())).toBeLessThanOrEqual(2);
    await movement.dispose();
    await page.getByRole("button", { name: "Jump to latest", exact: true }).click();
  }
  await expect(scroller.getByText("A later message from the same connection", { exact: true })).toBeInViewport();
  await expect(other).toHaveCount(1);
  await expect(other).toBeInViewport({ ratio: 1 });
  if (!reading) await expect.poll(gap).toBeLessThanOrEqual(2);
});
}

test("chat follows output after a card, preserves history reading and resumes at the bottom", async ({ page }) => {
  const { scroller, gap, send, output } = await openChat(page);
  const jump = page.getByRole("button", { name: "Jump to latest" });
  await expect(jump).toHaveCount(0);
  send({ type: "assistant_text", seq: 41, content: "Choose the next step", tool_input: { native_item: {
    type: "agentMessage", id: "question", questions: [{ title: "Choose the next step", options: ["Continue", "Review"] }],
  } } });
  await expect(scroller.getByRole("region", { name: "Question for you" })).toBeVisible();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  send({ type: "assistant_delta", content: output("First output") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("First output line 12");
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await observeTail(scroller);

  await scroller.hover();
  await page.mouse.wheel(0, 10000);
  await expect.poll(gap).toBeLessThanOrEqual(2);

  const viewport = await scroller.boundingBox();
  await scroller.hover();
  await page.mouse.wheel(0, -350);
  await expect.poll(gap).toBeGreaterThan(200);
  await expect(jump).toBeVisible();
  expect(await scroller.boundingBox()).toEqual(viewport);
  const top = await scroller.evaluate((element) => element.scrollTop);
  send({ type: "assistant_delta", content: output("While reading history") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("While reading history line 12");
  await observeScrollPosition(scroller, top);

  await jump.press("Enter");
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await expect(jump).toHaveCount(0);
  await expect(scroller).toBeFocused();
  send({ type: "assistant_delta", content: output("Resumed output") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("Resumed output line 12");
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await observeTail(scroller);
});

test("a cross-frame reply burst follows one continuous path to the latest output", async ({ page }, info) => {
  await page.emulateMedia({ reducedMotion: "no-preference" });
  const { scroller, send, gap } = await openChat(page);
  await page.evaluate(() => document.fonts.ready);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  const trace = await scroller.evaluateHandle((element) => {
    const samples: { at: number; top: number; bottom: number }[] = [];
    const writes: { at: number; before: number; after: number; gap: number }[] = [];
    const original = element.scrollTo;
    const startHeight = element.scrollHeight;
    element.scrollTo = (optionsOrX?: ScrollToOptions | number, y?: number) => {
      const before = element.scrollTop;
      const gap = element.scrollHeight - element.clientHeight - before;
      Reflect.apply(original, element, typeof optionsOrX === "number" ? [optionsOrX, y ?? 0] : [optionsOrX]);
      writes.push({ at: performance.now(), before, after: element.scrollTop, gap });
    };
    let frame = 0;
    const sample = () => {
      samples.push({ at: performance.now(), top: element.scrollTop, bottom: element.scrollHeight - element.clientHeight });
      frame = requestAnimationFrame(sample);
    };
    sample();
    return { snapshot: () => ({ samples, writes, growth: element.scrollHeight - startHeight }),
      stop: () => { cancelAnimationFrame(frame); element.scrollTo = original; } };
  });
  try {
    const start = Date.now();
    for (let index = 0; index < 3; index++) {
      const wait = start + index * 80 - Date.now();
      if (wait > 0) await new Promise((resolve) => setTimeout(resolve, wait));
      send({ type: "assistant_text", seq: 41 + index,
        content: `Short reply ${index}\n\n中文短段落保持自然阅读。\n\nA final short paragraph.` });
    }
    await expect(scroller.getByText("Short reply 2", { exact: true })).toBeAttached();
    await expect.poll(gap).toBeLessThanOrEqual(2);
    await observeFrames(scroller);
    const result = await trace.evaluate((record) => record.snapshot());
    await info.attach("reply-motion.json", { contentType: "application/json", body: JSON.stringify(result) });
    expect(result.growth, "the fixed reply sample grows approximately 300px").toBeGreaterThanOrEqual(250);
    expect(result.growth).toBeLessThanOrEqual(400);
    const fullGapWrites = result.writes.filter((write) => write.gap > 20 && Math.abs(write.after - write.before - write.gap) <= 2);
    expect(fullGapWrites.length, "separate replies must not each produce a full-gap jump").toBeLessThanOrEqual(1);
    const progress = result.samples.filter((sample, index, all) => index > 0 &&
      sample.top > all[index - 1].top && sample.bottom - sample.top > 2);
    expect(progress.length, "the rendered viewport shows intermediate forward positions").toBeGreaterThanOrEqual(3);
    for (let index = 0; index < 3; index++) await expect(scroller.getByText(`Short reply ${index}`, { exact: true })).toHaveCount(1);
  } finally { await trace.evaluate((record) => record.stop()); await trace.dispose(); }
});

test("continuous and delayed output stays pinned while history reading stays parked", async ({ page }) => {
  const { scroller, gap, send, output } = await openChat(page);
  for (let block = 0; block < 2; block++) {
    send({ type: "assistant_delta", content: output(`Bottom ${block}`) });
    await expect(scroller.getByTestId("streaming-text")).toContainText(`Bottom ${block} line 12`);
    await expect.poll(gap).toBeLessThanOrEqual(2);
    // Also exercise growth after the library's 100ms autoscroll observation.
    await observeTail(scroller);
  }
  await scroller.hover();
  await page.mouse.wheel(0, -400);
  await expect.poll(gap).toBeGreaterThan(300);
  const before = await scroller.evaluate((element) => element.scrollTop);
  for (let block = 0; block < 2; block++) {
    send({ type: "assistant_delta", content: output(`History ${block}`) });
    await expect(scroller.getByTestId("streaming-text")).toContainText(`History ${block} line 12`);
    await observeScrollPosition(scroller, before);
  }
  await page.mouse.wheel(0, 100000);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  send({ type: "assistant_delta", content: output("Following again") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("Following again line 12");
  await expect.poll(gap).toBeLessThanOrEqual(2);
});

test("virtual return restores both helper pages and live text without stealing focus, then rechecks after reconnect", async ({ page }) => {
  const row = (seq: number, content: string): Message => ({ role: "assistant", type: "text", seq, content,
    runtime_metadata: identity("helper", "part-" + seq) });
  const first = row(2, "First saved item");
  const second = row(3, "Second saved item");
  const live = row(104, "Live while away");
  const offline = row(105, "Collected offline");
  const unread = row(106, "Beyond the restored pages");
  const messages: Message[] = [{ role: "system", type: "native_subagent", seq: 1, runtime_metadata: helper.runtime_metadata,
    tool_input: helper }, first, second, ...Array.from({ length: 100 }, (_, i): Message => ({
    role: "assistant", type: "text", seq: i + 4, content: `Paragraph ${i}` }))];
  const snapshot = { messages, oldest_loaded_seq: 1, next_message_seq: 104, has_more_messages: false };
  const { scroller, send, replaceOnReconnect } = await openChat(page, snapshot);
  const reads: string[] = [];
  const url = "/api/sessions/follow-output/native-details/1?view=browser";
  let reconnected = false;
  const response = { anchor_seq: 1, child: helper, availability: "available" };
  await mockChatGet(page, url, route => {
    reads.push("start");
    return route.fulfill({ json: { ...response, messages: [first], next_after_seq: 2, has_more: true } });
  });
  await mockChatGet(page, url + "&after_seq=2", route => {
    reads.push("more");
    return route.fulfill({ json: { ...response, messages: reconnected ? [second, live, offline] : [second],
      next_after_seq: reconnected ? 105 : 3, has_more: reconnected } });
  });
  await mockChatGet(page, url + "&after_seq=105", route => {
    reads.push("next");
    return route.fulfill({ json: { ...response, messages: [unread], next_after_seq: 106, has_more: false } });
  });
  await expect(scroller.getByText("Paragraph 99")).toBeInViewport();
  await scroller.press("Home");
  await scroller.locator(".subagent-summary-row").click();
  await scroller.getByText("View saved log").click();
  const history = scroller.getByLabel("Saved helper details");
  const more = history.getByText("More saved items");
  await expect(more).toBeVisible();
  expect(reads).toEqual(["start"]);
  await more.click();
  await expect(history.getByText(second.content!)).toBeVisible();
  await scroller.press("End");
  await expect(history).toHaveCount(0);
  send({ ...live, type: "assistant_text" });
  await scroller.press("Home");
  await expect(history.getByText(live.content!)).toBeVisible();
  await expect(history.getByText(first.content!)).toBeVisible();
  await expect(history.getByText(second.content!)).toBeVisible();
  await expect(scroller.getByText("Back to summary")).not.toBeFocused();
  expect(reads).toEqual(["start", "more"]);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await jump.click();
  await expect(history).toHaveCount(0);
  await expect(scroller.getByText("Paragraph 99")).toBeInViewport();
  await scroller.getByText("Paragraph 99").evaluate(node => document.getSelection()!.selectAllChildren(node));
  await expect(jump).toHaveCount(0);
  reconnected = true;
  replaceOnReconnect({ ...snapshot, messages: [...messages, live, offline], next_message_seq: 106 });
  await expect(page.locator(".conn-status.on")).toBeHidden();
  await expect(page.locator(".conn-status.on")).toBeVisible();
  await observeFrames(scroller);
  expect(reads).toEqual(["start", "more"]);
  expect(await page.evaluate(() => document.getSelection()?.toString())).toBe("Paragraph 99");
  await expect(jump).toHaveCount(0);
  await page.evaluate(() => document.getSelection()?.removeAllRanges());
  await scroller.press("Home");
  await expect(history.getByText(offline.content!)).toBeVisible();
  await expect(history.getByText(second.content!)).toBeVisible();
  expect(reads).toEqual(["start", "more", "start", "more"]);
  await more.click();
  await expect(history.getByText(unread.content!)).toBeVisible();
  expect(reads).toEqual(["start", "more", "start", "more", "next"]);
});

test("helper history offers a return only for new text displayed beyond the last loaded page", async ({ page }) => {
  const { scroller, send } = await openChat(page, 4);
  const url = "/api/sessions/follow-output/native-details/5?view=browser";
  const row = (seq: number, content: string) => ({ seq, role: "assistant", type: "text",
    runtime_metadata: identity("helper", "row-" + seq), content });
  const first = row(6, Array.from({ length: 80 }, (_, i) => `Earlier note ${i}`).join("\n"));
  const unread = row(7, "Behind the unread page");
  const response = { anchor_seq: 5, child: helper, availability: "available" };
  await mockChatGet(page, url, route => route.fulfill({ json: { ...response,
    messages: [first], next_after_seq: 6, has_more: true } }));
  await mockChatGet(page, url + "&after_seq=6", route => route.fulfill({ json: { ...response,
    messages: [unread], next_after_seq: 7, has_more: false } }));
  send({ type: "subagent", ...helper, seq: 5 });
  send({ ...first, type: "assistant_text" });
  const card = scroller.locator(".subagent-card");
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await card.locator(".subagent-summary-row").click();
  await card.getByText("View saved log").click();
  const history = card.getByRole("region", { name: "Saved helper details" });
  const more = history.getByText("More saved items");
  await expect(more).toBeVisible();
  await card.getByText("Back to summary").scrollIntoViewIfNeeded();
  send({ ...unread, type: "assistant_text" });
  await observeFrames(scroller);
  await expect(history.getByText(unread.content)).toHaveCount(0);
  await expect(jump).toHaveCount(0);
  await more.evaluate((button: HTMLElement) => button.click());
  await expect(history.getByText(unread.content)).not.toBeInViewport();
  await expect(history.getByText(unread.content)).toHaveCount(1);
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  send({ type: "assistant_delta", runtime_metadata: identity("helper", "preview"), content: "Hidden preview" });
  await observeFrames(scroller);
  await expect(history.getByText("Hidden preview")).toHaveCount(0);
  await expect(jump).toHaveCount(0);
  const latest = row(8, "Newly saved while reading");
  send({ ...latest, type: "assistant_text" });
  await expect(history.getByText(latest.content)).toHaveCount(1);
  await expect(history.getByText(latest.content)).not.toBeInViewport();
  await expect(jump).toBeVisible();
});

for (const virtual of [false, true]) {
test(`AGY child history identifies an append from the sender on a saved page alone (virtual=${virtual})`, async ({ page }) => {
  const runtime_metadata: RuntimeMetadata = { ...acpAttempt, record: { version: 1,
    source: { ...acpRoot, session_id: "reader", parent_session_id: "parent" }, work: { card_id: "work" } } };
  const child = { task_id: "reader", card_id: "work", name: "Reader", status: "running", runtime_metadata };
  const reference = "/api/sessions/follow-output/messages/5";
  const preview: Message = { role: "assistant", type: "text", seq: 5, content: "Preview", body_state: "preview", detail_ref: reference };
  const card: Message = { role: "system", type: "native_subagent", seq: 6, tool_input: child, runtime_metadata };
  const { scroller, send } = await openChat(page, {
    messages: [preview, card], oldest_loaded_seq: 5, next_message_seq: 7, has_more_messages: true,
  }, [], { backend: "antigravity-cli" });
  if (virtual) await mockChatGet(page, `${reference}?view=browser`, route => route.fulfill({ json: {
    role: "assistant", type: "text", seq: 5, content: "Reading earlier output.\n\n".repeat(55),
  } }));
  const start = (seq: number, sender: string) => ({ seq, role: "system", type: "text", runtime_metadata,
    content: sender + " started", tool_input: { acp_session_message: {
      message_id: sender, mode: "patch", replace_content: true, sender_session_id: sender,
      recipient_session_id: sender === "reader" ? "parent" : "reader" } } });
  await mockChatGet(page, "/api/sessions/follow-output/native-details/6?view=browser", route => route.fulfill({ json: {
    anchor_seq: 6, child, availability: "available", next_after_seq: 4, has_more: false,
    messages: [{ seq: 2, role: "assistant", type: "text", runtime_metadata, content: "Earlier note\n".repeat(80) },
      start(3, "parent"), start(4, "reader")],
  } }));
  await scroller.locator(".subagent-summary-row").click();
  await scroller.getByText("View saved log").click();
  const history = scroller.getByLabel("Saved helper details");
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(history.getByText("reader started")).toHaveCount(1);
  if (virtual) {
    await scroller.getByRole("button", { name: "View full message" }).click();
    await expect(history).toHaveCount(0);
  } else await scroller.getByText("Back to summary").scrollIntoViewIfNeeded();
  const append = (seq: number, message_id: string) => send({ seq, type: "assistant_text", runtime_metadata,
    content: " and continued", tool_input: { acp_session_message: { message_id, mode: "append" } } });
  append(7, "parent");
  if (!virtual) await expect(history.getByText("parent started and continued")).toHaveCount(1);
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  send({ seq: 8, type: "assistant_text", runtime_metadata, content: "reader started",
    tool_input: { acp_session_message: { message_id: "reader", mode: "patch", replace_content: true } } });
  if (!virtual) await expect(history.locator('[data-helper-output-seq="8"]')).toHaveText("reader started");
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  append(9, "reader");
  const body = history.getByText("reader started and continued");
  if (virtual) {
    await expect(jump).toBeVisible();
    await expect(history).toHaveCount(0);
    await jump.click();
    await expect(body).toBeInViewport();
    await expect(history.getByText("parent started and continued")).toHaveCount(1);
    return;
  }
  await expect(body).toHaveCount(1);
  await expect(body).not.toBeInViewport();
  await expect(jump).toBeVisible();
});
}

test("helper history pauses tail following and restores the summary position under zoom", async ({ page }) => {
  const content = Array.from({ length: 100 }, (_, i) => `Saved line ${i}`).join("\n");
  await mockChatGet(page, "/api/sessions/follow-output/native-details/41?view=browser", route => route.fulfill({ json: {
    anchor_seq: 41, child: helper, availability: "available", next_after_seq: 42, has_more: false,
    messages: [{ role: "assistant", type: "text", seq: 42, content, runtime_metadata: identity("helper", "saved") }],
  } }));
  const { scroller, gap, send } = await openChat(page);
  await scroller.evaluate(node => { node.style.zoom = "1.25"; });
  send({ type: "subagent", ...helper, seq: 41 });
  const card = scroller.locator(".subagent-card");
  await card.locator(".subagent-summary-row").click();
  const log = card.getByText("View saved log");
  await scroller.hover({ position: { x: 5, y: 20 } });
  await page.mouse.wheel(0, 10000);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await observeFrames(scroller);
  const top = (await log.boundingBox())!.y;
  await log.click();
  const back = card.getByText("Back to summary");
  await expect(card.getByText(/Saved line 99/)).toBeVisible();
  await observeFrames(scroller);
  await expect(back).toBeInViewport();
  await expect(back).toBeFocused();
  await page.mouse.wheel(0, 130);
  await observeFrames(scroller);
  await back.click();
  await expect(log).toBeFocused();
  await observeFrames(scroller);
  await expect(log).toBeFocused();
  expect(Math.abs((await log.boundingBox())!.y - top)).toBeLessThanOrEqual(2);
});

test("manual helper expansion preserves reading and returning to the bottom follows native output", async ({ page }) => {
  await mockHelperDetails(page, 41);
  const { scroller, gap, send, output } = await openChat(page);
  send({ type: "subagent", ...helper, seq: 41 });
  const card = scroller.locator(".subagent-card");
  await expect(card).toHaveCount(1);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  for (let opening = 0; opening < 4; opening++) {
    const header = card.locator(".subagent-summary-row");
    await expect(header).toBeInViewport({ ratio: 1 });
    const movement = await trackTop(header);
    await header.click();
    await expect(card.getByRole("region", { name: "Saved helper details" })).toHaveCount(0);
    await card.getByText("View saved log").evaluate((button: HTMLElement) => button.click());
    await expect(card.getByRole("region", { name: "Saved helper details" })).toBeVisible();
    await expect(card.getByText("Helper history was not collected. Viewing it cannot recover missing content.")).toBeVisible();
    await observeFrames(scroller);
    expect(await movement.evaluate((tracker) => tracker.stop())).toBeLessThanOrEqual(2);
    await movement.dispose();
    await card.getByText("Back to summary").click();
    if (opening < 3) {
      await card.locator(".subagent-summary-row").click();
      await expect(card.getByRole("region", { name: "Saved helper details" })).toHaveCount(0);
      await expect.poll(gap).toBeLessThanOrEqual(2);
    }
  }
  await scroller.hover({ position: { x: 5, y: 20 } });
  await page.mouse.wheel(0, 100000);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await expect(scroller.locator('[data-item-index="40"] .subagent-card')).toHaveCount(1);
  const height = (await card.boundingBox())!.height;
  send({ type: "assistant_delta", content: output("Helper live"), runtime_metadata: identity("helper", "item") });
  await expect(card.locator(".subagent-summary")).toContainText("Helper live line 12");
  expect((await card.boundingBox())!.height - height).toBeGreaterThan(100);
  await expect(scroller.locator('[data-item-index="40"] .subagent-card')).toHaveCount(1);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  send({ type: "assistant_text", seq: 42, content: output("Helper live"), runtime_metadata: identity("helper", "item") });
  await expect.poll(gap).toBeLessThanOrEqual(2);
  for (const block of ["Native first", "Native second"]) {
    send({ type: "assistant_delta", content: output(block), runtime_metadata: identity("root", "root-item") });
    await expect(scroller.getByTestId("streaming-text")).toContainText(`${block} line 12`);
    await expect.poll(gap).toBeLessThanOrEqual(2);
  }
  send({ type: "assistant_text", seq: 43, content: output("Native first") + output("Native second"), runtime_metadata: identity("root", "root-item") });
  await expect(scroller.getByTestId("streaming-text")).toHaveCount(0);
  await expect(scroller.locator('[data-message-key="message:43"]')).toContainText("Native second line 12");
  await expect.poll(gap).toBeLessThanOrEqual(2);
});

test("hiding chat preserves history intent and following resumes only after returning to the bottom", async ({ page }) => {
  const { scroller, gap, send, output, session } = await openChat(page);
  await scroller.hover();
  await page.mouse.wheel(0, -350);
  await expect.poll(gap).toBeGreaterThan(200);
  const before = await scroller.evaluate((element) => element.scrollTop);
  await page.getByRole("button", { name: /^Schedules/ }).click();
  await expect(scroller).toBeHidden();
  send({ type: "assistant_delta", content: output("Hidden output") });
  await page.locator(".session-item", { hasText: session.name }).click();
  await expect(scroller).toBeVisible();
  await observeScrollPosition(scroller, before);
  await scroller.hover();
  await page.mouse.wheel(0, 100000);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await page.getByRole("button", { name: /^Schedules/ }).click();
  await expect(scroller).toBeHidden();
  send({ type: "assistant_delta", content: output("Hidden while following") });
  await page.locator(".session-item", { hasText: session.name }).click();
  await expect(scroller).toBeVisible();
  await expect.poll(gap).toBeLessThanOrEqual(2);
});

for (const cadence of ["quick", "sustained", "held"] as const) {
test(`native touch panning returns to the bottom and resumes following after pointer cancellation (${cadence})`, async ({ page }, info) => {
  const { scroller, gap, send, output } = await openChat(page);
  await scrollUpWithWheel(page, scroller, cadence === "quick" ? 200 : 350);
  await expect.poll(gap).toBeGreaterThan(150);
  const trace = await scroller.evaluateHandle((element) => {
    const events: { type: string; trusted: boolean; top: number; at: number; y?: number }[] = [];
    const types = ["pointerdown", "pointermove", "pointercancel", "pointerup", "touchstart", "touchmove", "touchend", "touchcancel", "scroll", "scrollend"];
    const record = (event: Event) => events.push({ type: event.type, trusted: event.isTrusted,
      top: element.scrollTop, at: performance.now(), y: event instanceof PointerEvent ? event.clientY : undefined });
    for (const type of types) element.addEventListener(type, record, { capture: true });
    return { events: () => events, stop: () => {
      for (const type of types) element.removeEventListener(type, record, { capture: true });
    } };
  });
  const touch = await page.context().newCDPSession(page);
  try {
    await touch.send("Emulation.setTouchEmulationEnabled", { enabled: true, maxTouchPoints: 2 });
    const box = (await scroller.boundingBox())!;
    const x = box.x + box.width / 2, y = box.y + box.height - 40;
    await touch.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x, y, id: 1 }] });
    const distances = cadence === "sustained" ? Array.from({ length: 16 }, (_, index) => (index + 1) * 30) : [30, 100, 200, 350, 450];
    for (const distance of distances) {
      await touch.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x, y: y - distance, id: 1 }] });
      await scroller.evaluate(async (_element, frames) => {
        for (let frame = 0; frame < frames; frame++) await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
      }, cadence === "quick" ? 1 : cadence === "held" && distance === 100 ? 40 : 4);
    }
    await touch.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
    await expect.poll(gap).toBeLessThanOrEqual(2);
    const events = await trace.evaluate((record) => record.events());
    const cancelled = events.find((event) => event.type === "pointercancel" && event.trusted);
    expect(cancelled, "the browser must actually take over native panning").toBeDefined();
    expect(events.some((event) => event.type === "scroll" && event.trusted &&
      event.at >= cancelled!.at && event.top > cancelled!.top)).toBe(true);
    if (cadence !== "quick") {
      const lastScroll = events.filter((event) => event.type === "scroll").at(-1)!;
      expect(lastScroll.at - cancelled!.at, "exercise active panning beyond the evidence inactivity window").toBeGreaterThan(500);
    }
    send({ type: "assistant_delta", content: output("After native touch return") });
    await expect(scroller.getByTestId("streaming-text")).toContainText("After native touch return line 12");
    await expect.poll(gap).toBeLessThanOrEqual(2);
  } finally {
    await info.attach("native-touch-events.json", { contentType: "application/json",
      body: JSON.stringify(await trace.evaluate((record) => record.events())) });
    await trace.evaluate((record) => record.stop());
    await trace.dispose();
    await touch.send("Emulation.setTouchEmulationEnabled", { enabled: false });
    await touch.detach();
  }
});
}

test("reversing native touch panning after reaching the bottom keeps reading paused", async ({ page }, info) => {
  const { scroller, gap, send, output } = await openChat(page);
  await scrollUpWithWheel(page, scroller, 350);
  await expect.poll(gap).toBeGreaterThan(300);
  const trace = await scroller.evaluateHandle((element) => {
    const events: { type: string; trusted: boolean; top: number }[] = [];
    const record = (event: Event) => events.push({ type: event.type, trusted: event.isTrusted, top: element.scrollTop });
    const types = ["pointercancel", "touchmove", "touchend", "scroll", "scrollend"];
    for (const type of types) element.addEventListener(type, record);
    return { events: () => events, stop: () => {
      for (const type of types) element.removeEventListener(type, record);
    } };
  });
  const touch = await page.context().newCDPSession(page);
  try {
    await touch.send("Emulation.setTouchEmulationEnabled", { enabled: true, maxTouchPoints: 1 });
    const box = (await scroller.boundingBox())!;
    const x = box.x + box.width / 2, y = box.y + box.height - 40;
    await touch.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x, y, id: 1 }] });
    const move = async (distance: number) => {
      await touch.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x, y: y - distance, id: 1 }] });
      await scroller.evaluate(async () => {
        for (let frame = 0; frame < 4; frame++) await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
      });
    };
    for (const distance of [30, 100, 300, 450]) await move(distance);
    await expect.poll(gap).toBeLessThanOrEqual(2);
    const held = await scroller.evaluate((element) => element.scrollTop);
    send({ type: "assistant_delta", content: output("While contact remains held") });
    await expect(scroller.getByTestId("streaming-text")).toContainText("While contact remains held line 12");
    await observeScrollPosition(scroller, held);
    for (const distance of [350, 250, 150]) await move(distance);
    await touch.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
    await expect.poll(() => trace.evaluate((record, top) => record.events().some((event) =>
      event.type === "scrollend" && event.trusted && event.top < top - 200), held)).toBe(true);
    const events = await trace.evaluate((record) => record.events());
    const cancellation = events.findIndex((event) => event.type === "pointercancel" && event.trusted);
    expect(cancellation).toBeGreaterThanOrEqual(0);
    expect(events.slice(cancellation + 1).some((event) => event.type === "touchmove" && event.trusted)).toBe(true);
    const parked = await scroller.evaluate((element) => element.scrollTop);
    expect(held - parked, "the same native gesture actually reversed the main list").toBeGreaterThan(200);
    send({ type: "assistant_delta", content: output("After reversing native touch") });
    await expect(scroller.getByTestId("streaming-text")).toContainText("After reversing native touch line 12");
    await observeScrollPosition(scroller, parked);
  } finally {
    await info.attach("native-touch-reversal.json", { contentType: "application/json", body: JSON.stringify(await trace.evaluate((record) => record.events())) });
    await trace.evaluate((record) => record.stop()); await trace.dispose(); await touch.detach();
  }
});

test("touch release hands ongoing forward scroll evidence to the viewport until it reaches the bottom", async ({ page }) => {
  const { scroller, gap, send, output } = await openChat(page);
  await scrollUpWithWheel(page, scroller, 350);
  await expect.poll(gap).toBeGreaterThan(300);
  // Controlled platform ordering, not a real fling: hold scrollend until the
  // whole progression completes. Programmatic scroll steps otherwise emit
  // separate scrollend events and do not model ongoing native inertia.
  const elapsed = await scroller.evaluate(async (element) => {
    const stopPrematureEnd = (event: Event) => { if (event.target === element && event.isTrusted) event.stopImmediatePropagation(); };
    document.addEventListener("scrollend", stopPrematureEnd, true);
    const point = (y: number, identifier = 71) => new Touch({ identifier, target: element, clientX: 400, clientY: y });
    const emit = (type: string, touches: Touch[], changedTouches = touches) => element.dispatchEvent(new TouchEvent(type, { bubbles: true, touches, targetTouches: touches, changedTouches }));
    const start = performance.now();
    try {
      element.dispatchEvent(new PointerEvent("pointerdown", { bubbles: true, pointerId: 7, pointerType: "touch", isPrimary: true, clientX: 400, clientY: 400 }));
      emit("touchstart", [point(400)]);
      emit("touchmove", [point(300)]);
      element.dispatchEvent(new PointerEvent("pointercancel", { bubbles: true, pointerId: 7, pointerType: "touch", isPrimary: true }));
      // An unrelated changed touch cannot release the current owner. Pointer
      // and Touch identifiers deliberately come from different number spaces.
      emit("touchend", [point(300)], [point(300, 72)]);
      emit("touchend", [], [point(300)]);
      const from = element.scrollTop;
      const bottom = element.scrollHeight - element.clientHeight;
      for (const fraction of [0.3, 0.65, 1]) {
        for (let frame = 0; frame < 20; frame++) await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
        element.scrollTop = from + (bottom - from) * fraction;
        element.dispatchEvent(new Event("scroll"));
      }
      element.dispatchEvent(new Event("scrollend"));
      return performance.now() - start;
    } finally { document.removeEventListener("scrollend", stopPrematureEnd, true); }
  });
  expect(elapsed, "ongoing progress outlives a single absolute evidence window").toBeGreaterThan(600);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  send({ type: "assistant_delta", content: output("After released touch progression") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("After released touch progression line 12");
  await expect.poll(gap).toBeLessThanOrEqual(2);
});

test("a native pinch cannot restore paused following", async ({ page }, info) => {
  const { scroller, gap, send, output } = await openChat(page);
  await scrollUpWithWheel(page, scroller, 200);
  await expect.poll(gap).toBeGreaterThan(150);
  const trace = await scroller.evaluateHandle((element) => {
    const events: { type: string; primary: boolean; trusted: boolean }[] = [];
    const record = (event: Event) => {
      const pointer = event as PointerEvent;
      events.push({ type: event.type, primary: pointer.isPrimary, trusted: event.isTrusted });
    };
    element.addEventListener("pointerdown", record); element.addEventListener("pointercancel", record);
    return { events: () => events, stop: () => {
      element.removeEventListener("pointerdown", record); element.removeEventListener("pointercancel", record);
    } };
  });
  const touch = await page.context().newCDPSession(page);
  try {
    await touch.send("Emulation.setTouchEmulationEnabled", { enabled: true, maxTouchPoints: 2 });
    const box = (await scroller.boundingBox())!;
    const x = box.x + box.width / 2, y = box.y + box.height / 2;
    const initialScale = await page.evaluate(() => visualViewport!.scale);
    await touch.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x: x - 40, y, id: 1 }] });
    // A small first movement precedes the second contact, before native pan
    // takeover. It must not leave usable one-finger evidence for the pinch.
    await touch.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x: x - 40, y: y - 5, id: 1 }] });
    await touch.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [
      { x: x - 40, y: y - 5, id: 1 }, { x: x + 40, y: y + 5, id: 2 },
    ] });
    for (const distance of [55, 75, 100]) {
      await touch.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [
        { x: x - distance, y: y - 5, id: 1 }, { x: x + distance, y: y + 5, id: 2 },
      ] });
      await scroller.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())));
    }
    await touch.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
    await expect.poll(() => page.evaluate(() => visualViewport!.scale)).toBeGreaterThan(initialScale + 0.1);
    const events = await trace.evaluate((record) => record.events());
    expect(events.some((event) => event.type === "pointerdown" && !event.primary && event.trusted)).toBe(true);
    expect(events.some((event) => event.type === "pointercancel" && event.trusted)).toBe(true);
    const parked = await scroller.evaluate((element) => element.scrollTop);
    send({ type: "assistant_delta", content: output("While pinching") });
    await expect(scroller.getByTestId("streaming-text")).toContainText("While pinching line 12");
    await observeScrollPosition(scroller, parked);
    await expect.poll(gap).toBeGreaterThan(150);
  } finally {
    await info.attach("native-pinch-events.json", { contentType: "application/json",
      body: JSON.stringify(await trace.evaluate((record) => record.events())) });
    await trace.evaluate((record) => record.stop()); await trace.dispose();
    await touch.detach();
  }
});

test("native touch scrolling inside tool output leaves main chat reading paused", async ({ page }) => {
  const { scroller, send, output } = await openChat(page);
  send({ type: "tool_result", seq: 41, output: Array.from({ length: 100 }, (_, index) => `Inner line ${index}`).join("\n") });
  const detail = scroller.locator(".msg-tool-result .tool-detail");
  await scroller.locator(".msg-tool-result .tool-header").click();
  await expect(detail).toBeVisible();
  await detail.scrollIntoViewIfNeeded();
  await expect(detail).toBeInViewport();
  const parked = await scroller.evaluate((element) => element.scrollTop);
  const innerTop = await detail.evaluate((element) => element.scrollTop);
  const touch = await page.context().newCDPSession(page);
  try {
    await touch.send("Emulation.setTouchEmulationEnabled", { enabled: true, maxTouchPoints: 1 });
    const box = (await detail.boundingBox())!;
    const x = box.x + box.width / 2, y = box.y + box.height - 20;
    await touch.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x, y, id: 1 }] });
    for (const distance of [30, 100, 180]) {
      await touch.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x, y: y - distance, id: 1 }] });
      await detail.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())));
    }
    await touch.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
    await expect.poll(() => detail.evaluate((element) => element.scrollTop)).toBeGreaterThan(innerTop + 100);
    await observeScrollPosition(scroller, parked);
    send({ type: "assistant_delta", content: output("After inner touch") });
    await expect(scroller.getByTestId("streaming-text")).toContainText("After inner touch line 12");
    await observeScrollPosition(scroller, parked);
  } finally { await touch.detach(); }
});

for (const navigation of ["wheel", "PageUp", "scrollbar", "touch"] as const) {
test(`upward ${navigation} invalidates measured output work before its animation frame`, async ({ page }, testInfo) => {
  const { scroller, gap, send, output } = await openChat(page);
  const touch = navigation === "touch" ? await page.context().newCDPSession(page) : null;
  if (touch) {
    await touch.send("Emulation.setTouchEmulationEnabled", { enabled: true, maxTouchPoints: 1 });
    await expect.poll(() => page.evaluate(() => navigator.maxTouchPoints)).toBe(1);
  }
  if (navigation === "scrollbar") {
    await scroller.evaluate((element) => { element.style.scrollbarGutter = "stable"; });
    await expect.poll(async () => (await scroller.evaluate(scrollbarThumb)).gutter).toBeGreaterThan(0);
  }
  if (navigation === "PageUp") await scroller.focus();
  await scroller.hover();
  const before = await scroller.evaluate((element) => element.scrollTop);
  const scrollEnd = navigation === "PageUp" || touch ? await trackScrollEnd(scroller) : null;
  // Delay browser frames after the real view has mounted. Flush one batch of
  // measurement notifications, then interrupt before their position writes.
  const frames = await page.evaluateHandle(() => {
    const request = window.requestAnimationFrame;
    const cancel = window.cancelAnimationFrame;
    let serial = 0;
    const pending = new Map<number, FrameRequestCallback>();
    let movement: { top: number; after: number; pendingWrites: number; focused: boolean } | null = null;
    let removeNavigationListener = () => {};
    const flush = () => {
      for (const id of [...pending.keys()]) {
        const callback = pending.get(id);
        pending.delete(id);
        callback?.(performance.now());
      }
    };
    window.requestAnimationFrame = (callback) => { const id = --serial; pending.set(id, callback); return id; };
    window.cancelAnimationFrame = (id) => { if (id < 0) pending.delete(id); else cancel(id); };
    return {
      count: () => pending.size,
      flush,
      watchNavigation: (element: HTMLElement, before: number) => {
        const onScroll = () => {
          if (element.scrollTop >= before) return;
          removeNavigationListener();
          const top = element.scrollTop;
          const pendingWrites = pending.size;
          const focused = document.activeElement === element;
          // Run pending writes at the first actual navigation event, before
          // keyboard animation can mask an unwanted return to the bottom.
          flush();
          movement = { top, after: element.scrollTop, pendingWrites, focused };
        };
        element.addEventListener("scroll", onScroll);
        removeNavigationListener = () => element.removeEventListener("scroll", onScroll);
      },
      movement: () => movement,
      release: () => {
        removeNavigationListener();
        window.requestAnimationFrame = request;
        window.cancelAnimationFrame = cancel;
        for (const callback of pending.values()) request(callback);
        pending.clear();
      },
    };
  });
  let movement;
  try {
    send({ type: "assistant_delta", content: output("Queued output") });
    await expect(scroller.getByTestId("streaming-text")).toContainText("Queued output line 12");
    await expect.poll(() => frames.evaluate((gate) => gate.count())).toBeGreaterThan(0);
    await frames.evaluate((gate) => gate.flush());
    await expect.poll(() => frames.evaluate((gate) => gate.count())).toBeGreaterThan(0);
    if (navigation !== "wheel") {
      const element = await scroller.elementHandle();
      await frames.evaluate((gate, args) => gate.watchNavigation(args.element! as HTMLElement, args.before), { element, before });
    }
    if (navigation === "wheel") await page.mouse.wheel(0, -350);
    else if (navigation === "PageUp") {
      // Let any preceding layout scroll finish before starting keyboard navigation.
      await expect.poll(() => scrollEnd!.evaluate((event) => event.settledTop())).not.toBeNull();
      await page.keyboard.press("PageUp");
    }
    else if (touch) {
      const box = (await scroller.boundingBox())!;
      const x = box.x + box.width / 2;
      const y = box.y + 80;
      await touch.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x, y, id: 1 }] });
      await touch.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x, y: y + 30, id: 1 }] });
      await touch.send("Input.dispatchTouchEvent", { type: "touchMove", touchPoints: [{ x, y: y + 400, id: 1 }] });
      await touch.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
    }
    else {
      const thumb = await scroller.evaluate(scrollbarThumb);
      expect(thumb.gutter).toBeGreaterThan(0);
      await page.mouse.move(thumb.x, thumb.y);
      await page.mouse.down();
      await page.mouse.move(thumb.x, thumb.y - 120);
      await page.mouse.up();
    }
    if (navigation !== "wheel") {
      await expect.poll(() => frames.evaluate((gate) => gate.movement())).not.toBeNull();
      movement = await frames.evaluate((gate) => gate.movement());
      expect.soft(movement!.after - movement!.top).toBeLessThanOrEqual(2);
    }
    await expect.poll(() => scroller.evaluate((element) => element.scrollTop)).toBeLessThan(before - 200);
    if (scrollEnd) {
      await expect.poll(() => scrollEnd.evaluate((event) => event.settledTop() ?? Infinity)).toBeLessThan(before - 200);
    }
  } finally {
    await frames.evaluate((gate) => gate.release());
    await frames.dispose();
    if (scrollEnd) {
      await scrollEnd.evaluate((event) => event.stop());
      await scrollEnd.dispose();
    }
    if (touch) {
      await touch.send("Emulation.setTouchEmulationEnabled", { enabled: false });
      await touch.detach();
    }
  }
  const jump = page.getByRole("button", { name: "Jump to latest" });
  try {
    await expect(jump).toBeVisible();
  } catch (error) {
    if (navigation === "PageUp") {
      const after = await scroller.evaluate((element) => ({
        top: element.scrollTop,
        height: element.scrollHeight,
        viewport: element.clientHeight,
        focused: document.activeElement === element,
      })).catch(() => null);
      await testInfo.attach("page-up-navigation", {
        body: JSON.stringify({ before, movement, after }, null, 2), contentType: "application/json",
      });
    }
    throw error;
  }
  const parked = await scroller.evaluate((element) => element.scrollTop);
  await observeScrollPosition(scroller, parked);
  send({ type: "assistant_delta", content: output("After interruption") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("After interruption line 12");
  await observeScrollPosition(scroller, parked);
  expect(await gap()).toBeGreaterThan(500);
  await scroller.hover();
  await page.mouse.wheel(0, 100000);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await expect(jump).toHaveCount(0);
  send({ type: "assistant_delta", content: output("After returning") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("After returning line 12");
  await expect.poll(gap).toBeLessThanOrEqual(2);
});
}

for (const readingHistory of [false, true]) {
test(`holding the native scrollbar during output preserves ${readingHistory ? "history reading" : "bottom following"} without dragging`, async ({ page }) => {
  const { scroller, gap, send, output } = await openChat(page);
  if (readingHistory) {
    await scrollUpWithWheel(page, scroller, 350);
    await expect.poll(gap).toBeGreaterThan(200);
  }
  const before = await scroller.evaluate((element) => element.scrollTop);
  const thumb = await scroller.evaluate(scrollbarThumb);
  expect(thumb.gutter).toBeGreaterThan(0);
  await page.mouse.move(thumb.x, thumb.y);
  await page.mouse.down();
  try {
    send({ type: "assistant_delta", content: output("While holding scrollbar") });
    await expect(scroller.getByTestId("streaming-text")).toContainText("While holding scrollbar line 12");
    await expect.poll(gap).toBeGreaterThan(100);
    await observeScrollPosition(scroller, before);
    if (!readingHistory) await expect(page.getByRole("button", { name: "Jump to latest" })).toHaveCount(0);
  } finally {
    await page.mouse.up();
  }
  if (!readingHistory) await expect.poll(gap).toBeLessThanOrEqual(2);
  send({ type: "assistant_delta", content: output("After scrollbar press") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("After scrollbar press line 12");
  if (readingHistory) {
    await observeScrollPosition(scroller, before);
  } else await expect.poll(gap).toBeLessThanOrEqual(2);
});
}

test("clicking above the native scrollbar thumb offers a return to the latest output", async ({ page }) => {
  const { scroller, gap } = await openChat(page);
  await scroller.evaluate((element) => { element.style.scrollbarGutter = "stable"; });
  await expect.poll(async () => (await scroller.evaluate(scrollbarThumb)).gutter).toBeGreaterThan(0);
  const thumb = await scroller.evaluate(scrollbarThumb);
  const trackY = (await scroller.boundingBox())!.y + 64;
  expect(thumb.gutter).toBeGreaterThan(0);
  await page.mouse.move(thumb.x, trackY);
  await page.mouse.down();
  try {
    await expect.poll(gap).toBeGreaterThan(200);
  } finally {
    await page.mouse.up();
  }
  await expect(page.getByRole("button", { name: "Jump to latest" })).toBeVisible();
});

test("reversing a native scrollbar drag upward offers a return to the latest output", async ({ page }) => {
  const { scroller, gap, send } = await openChat(page, 4);
  const jump = page.getByRole("button", { name: "Jump to latest" });
  await scroller.evaluate((element) => { element.style.scrollbarGutter = "stable"; });
  // Establish a stable scroll range while following. Output received after
  // expansion could independently offer the return before any thumb input.
  send({ type: "assistant_text", seq: 5, content: "Already saved before reading.\n\n".repeat(80) });
  send({ type: "tool_result", seq: 6, output: "Open this saved detail without scrolling." });
  const header = scroller.locator(".msg-tool-result .tool-header");
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await expect(header).toBeInViewport();
  await header.click();
  await expect.poll(() => scroller.evaluate((element) => element.scrollHeight - element.clientHeight)).toBeGreaterThan(700);
  await scroller.evaluate((element) => {
    element.scrollTop = element.scrollHeight - element.clientHeight - 450;
  });
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);

  const top = () => scroller.evaluate((element) => element.scrollTop);
  const before = await top();
  const thumb = await scroller.evaluate(scrollbarThumb);
  expect(thumb.gutter).toBeGreaterThan(0);
  await page.mouse.move(thumb.x, thumb.y);
  await page.mouse.down();
  try {
    await page.mouse.move(thumb.x, thumb.y + 24);
    await expect.poll(top).toBeGreaterThan(before + 40);
    await observeFrames(scroller);
    await expect(jump).toHaveCount(0);
    await page.mouse.move(thumb.x, thumb.y - 80);
    await expect.poll(top).toBeLessThan(before - 100);
    await expect(jump).toBeVisible();
  } finally {
    await page.mouse.up();
  }
});

test("Home offers a return when layout grows before the first scroll notification", async ({ page }) => {
  const { scroller, gap } = await openChat(page);
  await scroller.evaluate((element) => {
    const original = element.scrollTo.bind(element);
    element.scrollTo = ((options: ScrollToOptions | number, y?: number) => {
      if (typeof options === "number") original(options, y!);
      else original(options);
      if (typeof options === "number" || options.top !== 0 || options.behavior !== "instant") return;
      const viewport = element.querySelector("[data-viewport-type]")!;
      const spacer = document.createElement("div");
      spacer.style.height = "120px";
      spacer.dataset.layoutAfterHome = String(element.scrollTop);
      viewport.appendChild(spacer);
    }) as typeof element.scrollTo;
  });
  await scroller.press("Home");
  await expect(scroller.locator("[data-layout-after-home]")).toHaveAttribute("data-layout-after-home", "0");
  await expect.poll(gap).toBeGreaterThan(200);
  await expect(page.getByRole("button", { name: "Jump to latest" })).toBeVisible();
});

for (const intent of ["following", "reading"] as const) {
  test(`a cancelled native wheel preserves ${intent} through new output`, async ({ page }) => {
    const { scroller, gap, send } = await openChat(page);
    await scroller.hover();
    if (intent === "reading") {
      await page.mouse.wheel(0, -350);
      await expect(page.getByRole("button", { name: "Jump to latest" })).toBeVisible();
      // A layout/application write can reach bottom without restoring reading intent.
      await scroller.evaluate((element) => { element.scrollTop = element.scrollHeight; });
      await expect.poll(gap).toBeLessThanOrEqual(2);
    }
    const before = await scroller.evaluate((element) => {
      element.addEventListener("wheel", (event) => {
        event.preventDefault();
        event.stopPropagation();
        element.dataset.wheelResult = `${event.isTrusted}/${event.defaultPrevented}`;
      }, { once: true, passive: false });
      return element.scrollTop;
    });
    await page.mouse.wheel(0, intent === "following" ? -120 : 120);
    await expect(scroller).toHaveAttribute("data-wheel-result", "true/true");
    send({ type: "assistant_delta", content: ("New lines of output.\n").repeat(24) + "Static Footer final marker" });
    await expect(scroller.getByTestId("streaming-text")).toContainText("Static Footer final marker");
    if (intent === "following") {
      await expectFooterMarkerInViewport(scroller);
      await expect.poll(gap).toBeLessThanOrEqual(2);
    } else {
      await observeScrollPosition(scroller, before);
      expect(await gap()).toBeGreaterThan(100);
    }
  });
}

test("a touch preserves following when a layout clamp restores the original range", async ({ page }) => {
  const { scroller, gap, send } = await openChat(page);
  await scroller.evaluate((viewport) => {
    viewport.style.overflowAnchor = "none";
    const spacer = document.createElement("div");
    spacer.dataset.touchLayoutSpacer = "";
    spacer.style.height = "120px";
    viewport.querySelector("[data-viewport-type]")!.append(spacer);
    viewport.scrollTop = viewport.scrollHeight;
  });
  await expect.poll(gap).toBeLessThanOrEqual(2);
  const touch = await controlledTouch(scroller);
  const movement = await touch.evaluate(({ viewport, emit }) => {
    const before = viewport.scrollTop;
    const maximum = viewport.scrollHeight - viewport.clientHeight;
    emit("touchstart", 400);
    emit("touchmove", 405);
    const spacer = viewport.querySelector<HTMLElement>("[data-touch-layout-spacer]")!;
    spacer.style.height = "0px";
    const after = viewport.scrollTop;
    spacer.style.height = "120px";
    viewport.dispatchEvent(new Event("scroll"));
    emit("touchend", 405);
    return { before, after, rangeRestored: maximum === viewport.scrollHeight - viewport.clientHeight };
  }).finally(() => touch.dispose());
  expect(movement.rangeRestored).toBe(true);
  expect(Math.abs(movement.before - movement.after)).toBeGreaterThan(60);
  send({ type: "assistant_delta", content: ("New output after the touch.\n").repeat(24) + "Static Footer final marker" });
  await expect(scroller.getByTestId("streaming-text")).toContainText("Static Footer final marker");
  await expectFooterMarkerInViewport(scroller);
  await observeFrames(scroller);
  await expect(page.getByRole("button", { name: "Jump to latest" })).toHaveCount(0);
});

test("touch navigation survives physical progress past the rounded range under CSS zoom", async ({ page }) => {
  const { scroller, send } = await openChat(page);
  await scrollUpWithWheel(page, scroller, 350);
  await expect(page.getByRole("button", { name: "Jump to latest" })).toBeVisible();
  const width = await scroller.evaluate((viewport) => viewport.clientWidth);
  await scroller.evaluate((viewport) => { viewport.style.zoom = "2"; });
  await expect.poll(() => scroller.evaluate((viewport) => viewport.clientWidth)).toBeLessThan(width);
  const touch = await controlledTouch(scroller);
  try {
    const movement = await touch.evaluate(({ viewport, emit }) => {
      const spacer = document.createElement("div");
      viewport.querySelector("[data-viewport-type]")!.append(spacer);
      for (let step = 0; step < 16; step++) {
        spacer.style.height = `${12 + step * 0.25}px`;
        const range = viewport.scrollHeight - viewport.clientHeight;
        viewport.scrollTop = viewport.scrollHeight;
        const physical = viewport.scrollTop;
        if (physical <= range) continue;
        viewport.scrollTop = range;
        if (viewport.scrollTop !== range) continue;
        emit("touchstart", 400);
        emit("touchmove", 390);
        emit("touchend", 390);
        viewport.scrollTop = physical;
        viewport.dispatchEvent(new Event("scroll"));
        return { from: range, to: viewport.scrollTop, rangeAfter: viewport.scrollHeight - viewport.clientHeight };
      }
      return null;
    });
    expect(movement).not.toBeNull();
    expect(movement!.rangeAfter).toBe(movement!.from);
    expect(movement!.to - movement!.from).toBeGreaterThan(0);
    expect(movement!.to - movement!.from).toBeLessThanOrEqual(1);
    send({ type: "assistant_delta", content: ("New text after the zoomed return.\n").repeat(24) + "Static Footer final marker" });
    await expect(scroller.getByTestId("streaming-text")).toContainText("Static Footer final marker");
    await expectFooterMarkerInViewport(scroller);
  } finally { await touch.dispose(); }
});

test("touch reading survives a same-line native item update before the scroll report", async ({ page }) => {
  const { scroller, gap, send } = await openChat(page);
  const runtime = { runtime_metadata: identity("root", "root-item") };
  const preview = scroller.getByTestId("streaming-text");
  send({ type: "assistant_delta", content: "Short line", ...runtime });
  await expect(preview.getByText("Short line", { exact: true })).toBeVisible();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  const touch = await controlledTouch(scroller);
  const scrollGate = await holdNativeScroll(scroller);
  try {
    const old = await touch.evaluate(({ viewport, emit }) => {
      emit("touchstart", 400);
      emit("touchmove", 450);
      const before = viewport.scrollTop;
      viewport.scrollTop = before - 160;
      return { before, top: viewport.scrollTop, range: viewport.scrollHeight - viewport.clientHeight };
    });
    expect(old.before - old.top).toBeGreaterThan(100);
    send({ type: "assistant_delta", content: "!", ...runtime });
    await expect(preview.getByText("Short line!", { exact: true })).toBeVisible();
    const updated = await touch.evaluate(({ viewport, emit }) => {
      const state = { top: viewport.scrollTop, range: viewport.scrollHeight - viewport.clientHeight };
      viewport.dispatchEvent(new Event("scroll"));
      emit("touchend", 450);
      return state;
    });
    expect(updated).toEqual({ top: old.top, range: old.range });
    await scrollGate.evaluate((gate) => gate.release());
    await expect(page.getByRole("button", { name: "Jump to latest" })).toBeVisible();
    const parked = await scroller.evaluate((viewport) => viewport.scrollTop);
    send({ type: "assistant_delta", content: "\n" + "Additional output.\n".repeat(24), ...runtime });
    await expect(preview).toContainText("Additional output.");
    await observeScrollPosition(scroller, parked);
    expect(await gap()).toBeGreaterThan(200);
  } finally {
    await scrollGate.evaluate((gate) => gate.release());
    await scrollGate.dispose();
    await touch.dispose();
  }
});

test("touch reading survives idle publication before the scroll report", async ({ page }) => {
  const { scroller, gap, send } = await openChat(page);
  const loading = scroller.locator(".msg-loading");
  await expect(loading).toBeInViewport();
  const touch = await controlledTouch(scroller);
  const scrollGate = await holdNativeScroll(scroller);
  try {
    const movement = await touch.evaluate(({ viewport, emit }) => {
      const before = viewport.scrollTop;
      emit("touchstart", 400);
      emit("touchmove", 450);
      viewport.scrollTop = before - 120;
      return { before, top: viewport.scrollTop, range: viewport.scrollHeight - viewport.clientHeight };
    });
    expect(movement.before - movement.top).toBe(120);
    send({ type: "status", status: "idle" });
    await expect(loading).toHaveCount(0);
    const after = await touch.evaluate(({ viewport, emit }) => {
      const sample = { top: viewport.scrollTop, range: viewport.scrollHeight - viewport.clientHeight };
      viewport.dispatchEvent(new Event("scroll"));
      emit("touchend", 450);
      return sample;
    });
    expect(after.top).toBe(movement.top);
    expect(after.range).not.toBe(movement.range);
    await scrollGate.evaluate((gate) => gate.release());
    await expect(page.getByRole("button", { name: "Jump to latest" })).toBeVisible();
    const parked = await scroller.evaluate((viewport) => viewport.scrollTop);
    send({ type: "status", status: "running" });
    send({ type: "assistant_delta", content: ("Output after the state update.\n").repeat(24) });
    await expect(scroller.getByTestId("streaming-text")).toContainText("Output after the state update.");
    await observeScrollPosition(scroller, parked);
    expect(await gap()).toBeGreaterThan(200);
  } finally {
    await scrollGate.evaluate((gate) => gate.release());
    await scrollGate.dispose();
    await touch.dispose();
  }
});

test("touch reading survives a stationary range change before the next scroll", async ({ page }) => {
  const { scroller, gap, send, session } = await openChat(page);
  const touch = await controlledTouch(scroller);
  try {
    const result = await touch.evaluate(async ({ viewport, emit }, sessionId) => {
      // Use the production event handler synchronously to keep the publication
      // and following movement in the same browser task.
      const modulePath = "/src/hooks/useWebSocket.ts";
      const { handleWsMessage }: typeof import("../src/hooks/useWebSocket") = await import(modulePath);
      const before = viewport.scrollTop;
      const range = viewport.scrollHeight - viewport.clientHeight;
      emit("touchstart", 400);
      emit("touchmove", 450);
      // This parent is outside the observed scroll subtree. ResizeObserver
      // can only report after this task, after the store publication and move.
      viewport.parentElement!.style.maxHeight = `${viewport.clientHeight - 80}px`;
      const resized = { top: viewport.scrollTop, range: viewport.scrollHeight - viewport.clientHeight };
      handleWsMessage({ type: "status", status: "idle", session_id: sessionId });
      viewport.scrollTop -= 120;
      viewport.dispatchEvent(new Event("scroll"));
      emit("touchend", 450);
      return { before, range, resized, after: viewport.scrollTop };
    }, session.id);
    expect(result.resized.top).toBe(result.before);
    expect(result.resized.range - result.range).toBeGreaterThan(40);
    expect(result.before - result.after).toBe(120);
    await expect(scroller.locator(".msg-loading")).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Jump to latest" })).toBeVisible();
    const parked = await scroller.evaluate((viewport) => viewport.scrollTop);
    send({ type: "status", status: "running" });
    send({ type: "assistant_delta", content: "Output after the resized touch.\n".repeat(24) });
    await expect(scroller.getByTestId("streaming-text")).toContainText("Output after the resized touch.");
    await observeScrollPosition(scroller, parked);
    expect(await gap()).toBeGreaterThan(200);
  } finally { await touch.dispose(); }
});

test("touch reading survives a scroll reported after history page arrival", async ({ page }) => {
  const pages = await mockHistoryPages(page);
  const { scroller, replaceOnReconnect } = await openChat(page);
  const row = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `History ${seq}` });
  replaceOnReconnect({ messages: Array.from({ length: 40 }, (_, index) => row(index + 200)),
    next_message_seq: 240, oldest_loaded_seq: 200, has_more_messages: true });
  await expect(scroller.getByText("History 239", { exact: true })).toBeInViewport();
  await scroller.evaluate((viewport) => {
    viewport.style.overflowAnchor = "none";
    viewport.scrollTop = 320;
  });
  await expect.poll(() => scroller.evaluate((viewport) => viewport.scrollTop)).toBe(320);
  await scroller.getByRole("button", { name: "Load earlier messages" }).evaluate((button) => (button as HTMLButtonElement).click());
  await expect.poll(() => pages.length).toBe(1);
  await expect(page.getByRole("button", { name: "Jump to latest" })).toHaveCount(0);
  const touch = await controlledTouch(scroller);
  const scrollGate = await holdNativeScroll(scroller);
  try {
    const moved = await touch.evaluate(({ viewport, emit }) => {
      const before = viewport.scrollTop;
      emit("touchstart", 400);
      emit("touchmove", 500);
      viewport.scrollTop = 145;
      return before - viewport.scrollTop;
    });
    expect(moved).toBeGreaterThan(100);
    const height = await scroller.evaluate((viewport) => viewport.scrollHeight);
    const passage = scroller.getByText("History 205", { exact: true });
    await expect(passage).toBeInViewport();
    const offset = (await passage.boundingBox())!.y;
    await pages[0].fulfill({ json: { messages: Array.from({ length: 15 }, (_, index) => row(index + 185)),
      oldest_loaded_seq: 185, has_more_messages: false } });
    await observeFrames(scroller);
    await expect(scroller.getByRole("button", { name: "Loading earlier messages…" })).toBeDisabled();
    expect(await scroller.evaluate(viewport => viewport.scrollHeight)).toBe(height);
    await touch.evaluate(({ viewport, emit }) => {
      viewport.dispatchEvent(new Event("scroll"));
      emit("touchend", 500);
    });
    await scrollGate.evaluate((gate) => gate.release());
    await expect.poll(() => scroller.evaluate(viewport => viewport.scrollHeight)).toBeGreaterThan(height);
    await observeFrames(scroller);
    expect(Math.abs((await passage.boundingBox())!.y - offset)).toBeLessThanOrEqual(2);
    await expect(page.getByRole("button", { name: "Jump to latest" })).toBeVisible();
  } finally {
    await scrollGate.evaluate((gate) => gate.release());
    await scrollGate.dispose();
    await touch.dispose();
  }
});

for (const destination of ["top", "tail"] as const) {
  test(`touch navigation to the ${destination} takes over a queued replacement window correction`, async ({ page }) => {
    const pages = await mockHistoryPages(page);
    const { scroller, gap, send, replaceOnReconnect } = await openChat(page);
    const row = (seq: number, content = `History ${seq}`): Message => ({ role: "assistant", type: "text", seq, content });
    replaceOnReconnect({ messages: Array.from({ length: 40 }, (_, index) => row(index + 200)),
      next_message_seq: 240, oldest_loaded_seq: 200, has_more_messages: false });
    await expect(scroller.getByText("History 239", { exact: true })).toBeInViewport();
    await scrollUpWithWheel(page, scroller, 350);
    await expect(page.getByRole("button", { name: "Jump to latest" })).toBeVisible();
    const readingSeq = await scroller.evaluate((viewport) => {
      const top = viewport.getBoundingClientRect().top;
      const rows = [...viewport.querySelectorAll<HTMLElement>("[data-message-key]")];
      return Number(rows.find((element) => element.getBoundingClientRect().top >= top)!.dataset.messageKey!.split(":")[1]);
    });
    const gate = await holdAnimationFrames(page);
    const touch = await controlledTouch(scroller);
    try {
      replaceOnReconnect({ messages: Array.from({ length: 50 }, (_, index) => {
        const seq = index + 190;
        return row(seq, seq === readingSeq ? "Replacement reading anchor" : undefined);
      }), next_message_seq: 240, oldest_loaded_seq: 190, has_more_messages: true });
      await expect(scroller.getByText("Replacement reading anchor", { exact: true })).toBeVisible();
      expect(await gate.evaluate((frames) => frames.count())).toBeGreaterThan(0);
      const before = await touch.evaluate(({ viewport, emit }, destination) => {
        const before = viewport.scrollTop;
        emit("touchstart", 400);
        const y = destination === "top" ? 500 : 300;
        emit("touchmove", y);
        if (destination !== "top") emit("touchend", y);
        return before;
      }, destination);
      const moved = await touch.evaluate(({ viewport, emit }, { before, destination }) => {
        viewport.scrollTop = destination === "top" ? 0 : viewport.scrollHeight;
        viewport.dispatchEvent(new Event("scroll"));
        if (destination === "top") emit("touchend", 500);
        return Math.abs(viewport.scrollTop - before);
      }, { before, destination });
      expect(moved).toBeGreaterThan(40);
      await gate.evaluate((frames) => frames.release());
      if (destination === "top") {
        await expect.poll(() => pages.length).toBe(1);
        expect(new URL(pages[0].request().url()).searchParams.get("before_seq")).toBe("190");
        await pages[0].fulfill({ json: { messages: [], oldest_loaded_seq: 190, has_more_messages: false } });
        await expect(scroller.getByText("History 190", { exact: true })).toBeInViewport();
      } else {
        send({ type: "assistant_delta", content: ("New output after late touch arrival.\n").repeat(24) + "Static Footer final marker" });
        await expect(scroller.getByTestId("streaming-text")).toContainText("Static Footer final marker");
        await expectFooterMarkerInViewport(scroller);
        await expect.poll(gap).toBeLessThanOrEqual(2);
        expect(pages).toHaveLength(0);
      }
    } finally {
      await touch.dispose();
      await gate.evaluate((frames) => frames.release());
      await gate.dispose();
    }
  });
}

for (const input of ["cancelled wheel", "stationary thumb"] as const) {
test(`a ${input} and restored layout range do not offer a jump`, async ({ page }) => {
  const { scroller, gap } = await openChat(page);
  await scroller.evaluate((element) => {
    const spacer = document.createElement("div");
    spacer.dataset.testLayoutSpacer = "";
    spacer.style.height = "120px";
    const content = element.querySelector("[data-viewport-type]");
    if (!content) throw new Error("Missing Virtuoso layout viewport");
    content.appendChild(spacer);
    element.style.overflowAnchor = "none";
    element.style.scrollbarGutter = "stable";
    element.scrollTop = element.scrollHeight;
  });
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await scroller.evaluate((element, input) => {
    const spacer = element.querySelector<HTMLElement>("[data-test-layout-spacer]")!;
    const changeLayout = (event: Event) => {
      if (input === "cancelled wheel") event.preventDefault();
      const before = element.scrollTop;
      const height = element.scrollHeight;
      spacer.style.height = "0px";
      const clamped = element.scrollTop;
      spacer.style.height = "120px";
      const restored = element.scrollHeight;
      spacer.dataset.movement = JSON.stringify({ before, clamped, height, restored, cancelled: event.defaultPrevented });
    };
    element.addEventListener(input === "cancelled wheel" ? "wheel" : "pointerdown", changeLayout,
      { once: true, passive: false });
  }, input);
  if (input === "cancelled wheel") {
    await scroller.hover();
    await page.mouse.wheel(0, -120);
  } else {
    const thumb = await scroller.evaluate(scrollbarThumb);
    expect(thumb.gutter).toBeGreaterThan(0);
    await page.mouse.move(thumb.x, thumb.y);
    await page.mouse.down();
  }
  try {
    const spacer = scroller.locator("[data-test-layout-spacer]");
    await expect(spacer).toHaveAttribute("data-movement", /cancelled/);
    const movement = JSON.parse((await spacer.getAttribute("data-movement"))!);
    if (input === "cancelled wheel") expect(movement.cancelled).toBe(true);
    expect(movement.restored).toBe(movement.height);
    expect(movement.before - movement.clamped).toBeGreaterThan(80);
    if (input === "stationary thumb") await expect.poll(gap).toBeGreaterThan(60);
    await observeFrames(scroller);
    await expect(page.getByRole("button", { name: "Jump to latest" })).toHaveCount(0);
  } finally {
    if (input === "stationary thumb") await page.mouse.up();
  }
  await expect(page.getByRole("button", { name: "Jump to latest" })).toHaveCount(0);
});
}

test("output during a native scrollbar drag keeps history parked on release", async ({ page }) => {
  const { scroller, gap, send, output } = await openChat(page);
  const thumb = await scroller.evaluate(scrollbarThumb);
  expect(thumb.gutter).toBeGreaterThan(0);
  await page.mouse.move(thumb.x, thumb.y);
  await page.mouse.down();
  try {
    // Establish real navigation before changing the native thumb's layout;
    // Chromium can stop tracking a held thumb when its dimensions change.
    const before = await scroller.evaluate((element) => element.scrollTop);
    await page.mouse.move(thumb.x, thumb.y - 120);
    await expect.poll(() => scroller.evaluate((element) => element.scrollTop)).toBeLessThan(before - 200);
    const height = await scroller.evaluate((element) => element.scrollHeight);
    send({ type: "assistant_delta", content: output("During thumb drag") });
    await expect(scroller.getByTestId("streaming-text")).toContainText("During thumb drag line 12");
    await expect.poll(() => scroller.evaluate((element) => element.scrollHeight)).toBeGreaterThan(height);
  } finally {
    await page.mouse.up();
  }
  const parked = await scroller.evaluate((element) => element.scrollTop);
  send({ type: "assistant_delta", content: output("After thumb drag") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("After thumb drag line 12");
  await observeScrollPosition(scroller, parked);
  expect(await gap()).toBeGreaterThan(500);
});

test("an upward wheel with no scrollable history preserves following as output grows", async ({ page }) => {
  const { scroller, gap, send, output } = await openChat(page, 1);
  await expect.poll(gap).toBe(0);
  await scroller.hover();
  await page.mouse.wheel(0, -350);
  await observeTail(scroller);
  for (let block = 0; block < 4; block++) {
    send({ type: "assistant_delta", content: output(`Short history ${block}`) });
    await expect(scroller.getByTestId("streaming-text")).toContainText(`Short history ${block} line 12`);
    await expect.poll(gap).toBeLessThanOrEqual(2);
  }
  await expect.poll(gap).toBeLessThanOrEqual(2);
});

test("scrolling inside tool output preserves main chat following", async ({ page }) => {
  const { scroller, gap, send, output } = await openChat(page);
  send({ type: "tool_result", seq: 41, output: Array.from({ length: 100 }, (_, index) => `Tool line ${index}`).join("\n") });
  const result = scroller.locator(".msg-tool-result");
  await result.locator(".tool-header").click();
  const detail = result.locator(".tool-detail");
  await expect(detail).toBeVisible();
  // Opening is a reading action. Explicitly return to the main list's bottom
  // before verifying that navigation consumed by its inner pane leaves it there.
  await scroller.hover({ position: { x: 5, y: 20 } });
  await page.mouse.wheel(0, 100000);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  await detail.evaluate((element) => { element.scrollTop = 500; });
  const before = await detail.evaluate((element) => element.scrollTop);
  await detail.hover();
  await page.mouse.wheel(0, -150);
  await expect.poll(() => detail.evaluate((element) => element.scrollTop)).toBeLessThan(before - 100);
  await detail.focus();
  await expect(detail).toBeFocused();
  const beforeKey = await detail.evaluate((element) => element.scrollTop);
  await page.keyboard.press("PageUp");
  await expect.poll(() => detail.evaluate((element) => element.scrollTop)).toBeLessThan(beforeKey - 100);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  send({ type: "assistant_delta", content: output("After inner scroll") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("After inner scroll line 12");
  await expect.poll(gap).toBeLessThanOrEqual(2);
});

test("an upward scroll just before expansion keeps the reading row above the growing result", async ({ page }) => {
  const { scroller, send, gap } = await openChat(page);
  send({ type: "tool_result", seq: 41, output: "Reading\n".repeat(100) });
  const header = scroller.locator(".msg-tool-result .tool-header");
  await expect(header).toBeInViewport({ ratio: 1 });
  await expect.poll(gap).toBeLessThanOrEqual(2);
  // Deliver movement and activation within one rendering update. The
  // list measures the taller row while its direction is still upward.
  const parked = await header.evaluate(button => new Promise<number>(resolve => {
    requestAnimationFrame(() => {
      const viewport = button.closest<HTMLElement>(".chat-messages")!;
      viewport.scrollTop -= 32;
      resolve(viewport.scrollTop);
      (button as HTMLButtonElement).click();
    });
  }));
  await expect(scroller.locator(".tool-detail")).toBeVisible();
  await observeScrollPosition(scroller, parked);
  await expect(scroller.getByText("Saved row 40", { exact: true })).toBeInViewport();
});

test("an open ACP step counts new patch text but not an identical settlement", async ({ page }) => {
  const { scroller, send, gap } = await openChat(page, 4, [], { backend: "antigravity-cli" });
  const reference = "/api/sessions/follow-output/messages/5";
  await mockChatGet(page, `${reference}?view=browser`, route => route.fulfill({ json: {
    role: "assistant", type: "text", seq: 5, content: "Earlier output.\n\n".repeat(55),
  } }));
  send({ type: "assistant_text", seq: 5, content: "Earlier preview", body_state: "preview", detail_ref: reference });
  const common = { runtime_metadata: { ...acpMetadata, tool_call_id: "read" }, tool_use_id: "read", tool: "read_file" };
  const _acp = { version: 1, kind: "read", status: "completed" };
  send({ ...common, type: "tool_use", seq: 6, input: { _acp: { ..._acp, status: "in_progress" } } });
  const patch = (seq: number, text: string) => send({ ...common, type: "tool_patch", seq, tool_input: { _acp },
    content: { mode: "update", content: [{ type: "content", content: { type: "text", text } }] } });
  patch(7, "Already seen");
  await scroller.getByRole("button", { name: /read_file/ }).click();
  await expect(scroller.getByText(/Already seen/)).toBeInViewport();
  await scroller.getByRole("button", { name: "View full message" }).click();
  await expect.poll(gap).toBeGreaterThan(500);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  send({ ...common, type: "tool_result", seq: 8, output: "", is_error: false,
    tool_input: { acp_output: "content", _acp } });
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  patch(9, "Already seen");
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  patch(10, "Already seen\nNew line");
  await expect(jump).toBeVisible();
  await jump.click();
  await expect(scroller.getByText(/New line/)).toBeInViewport();
});

const longDiagnosis = "WWW ".repeat(28);

async function pausedRead(page: Page, mode: "log" | "saved" | "failure", virtual = false) {
  const { scroller, send } = await openChat(page, 4, [], { backend: "antigravity-cli" });
  const reference = "/api/sessions/follow-output/messages/5";
  await mockChatGet(page, reference + "?view=browser", route => route.fulfill({ json: {
    role: "assistant", type: "text", seq: 5, content: "Earlier output.\n\n".repeat(virtual ? 55 : 15),
  } }));
  send({ type: "assistant_text", seq: 5, content: "Earlier preview", body_state: "preview", detail_ref: reference });
  const call = { runtime_metadata: { ...acpMetadata, tool_call_id: "read" }, tool_use_id: "read", tool: "read_file" };
  const _acp = { version: 1, kind: "read", status: mode === "failure" ? "failed" : "completed" };
  const patch = (seq: number, text: string, omitted = 0) => ({ ...call, type: "tool_patch", seq,
    tool_input: { _acp, ...(omitted && { output_capture: {
      content: { state: "head_tail", received_chars: text.length + omitted, omitted_chars: omitted },
    } }) },
    content: { mode: "update", content: [{ type: "content", content: { type: "text", text } }] } });
  const original = mode === "log" ? "Saved line\n".repeat(60) : "Saved first line\nSaved last line";
  send({ ...call, type: "tool_use", seq: 6, input: { _acp } });
  if (mode === "saved") {
    const detail_ref = "/api/sessions/follow-output/messages/7";
    await mockChatGet(page, detail_ref + "?view=browser", route => route.fulfill({ json: {
      ...patch(7, original, 1000), role: "tool",
    } }));
    send({ ...call, type: "tool_patch", seq: 7, body_state: "preview", detail_ref,
      tool_patch_omitted: ["content"], tool_input: { _acp }, content: { mode: "update" } });
  } else send(patch(7, mode === "log" ? original : longDiagnosis + "one"));
  send({ ...call, type: "tool_result", seq: 8, output: "", is_error: mode === "failure",
    tool_input: { acp_output: "content", _acp } });
  const step = scroller.getByRole("button", { name: /read_file/ });
  if (mode === "failure") {
    await expect(step).toContainText("Failed");
    const reason = step.locator("[data-step-failure]");
    await expect(reason).toContainText("one");
    expect(await reason.evaluate(node => node.scrollWidth > node.clientWidth)).toBe(true);
  } else {
    await step.click();
    await expect(scroller.locator("[data-tool-field]")).toHaveText(original);
  }
  await scroller.getByRole("button", { name: "View full message" }).click();
  await observeFrames(scroller);
  if (virtual) await expect(step).toHaveCount(0);
  else {
    await expect(step).toBeVisible();
    await expect(step).not.toBeInViewport();
  }
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);
  const delayUpdate = async (seq: number, text: string) => {
    const detail_ref = `/api/sessions/follow-output/messages/${seq}`;
    const { promise: response, resolve: release } = deferred<void>();
    await mockChatGet(page, detail_ref + "?view=browser", async route => {
      await response;
      await route.fulfill({ json: { ...patch(seq, text), role: "tool" } });
    });
    send({ ...call, type: "tool_patch", seq, body_state: "preview", detail_ref,
      tool_patch_omitted: ["content"], tool_input: { _acp }, content: { mode: "update" } });
    return release;
  };
  return { scroller, jump, original, step, delayUpdate, update: (...args: Parameters<typeof patch>) => send(patch(...args)) };
}

for (const virtual of [false, true]) {
  test(`an open step counts only changes inside its log clip (virtual=${virtual})`, async ({ page }) => {
    const { scroller, jump, original, update } = await pausedRead(page, "log", virtual);
    update(9, original + "Clipped tail");
    await observeFrames(scroller);
    await expect(jump).toHaveCount(0);
    update(10, "Changed prefix\n" + original + "Clipped tail");
    await expect(jump).toBeVisible();
  });

  test(`a closed failed step counts a late readable diagnosis (virtual=${virtual})`, async ({ page }) => {
    const { scroller, step, jump, update } = await pausedRead(page, "failure", virtual);
    update(9, longDiagnosis + "two");
    await observeFrames(scroller);
    await expect(jump).toHaveCount(0);
    update(10, "secret token");
    await observeFrames(scroller);
    await expect(jump).toHaveCount(0);
    update(11, "Missing file");
    await expect(jump).toBeVisible();
    await jump.click();
    await expect(step).toContainText("Missing file");
  });
}

for (const changed of [true, false]) {
  test(`an open step waits for a delayed update body before offering a return (changed=${changed})`, async ({ page }) => {
    const { scroller, jump, original, delayUpdate } = await pausedRead(page, "saved");
    const text = changed ? original + " changed" : original;
    const release = await delayUpdate(9, text);
    try {
      await expect(scroller.getByText("Loading saved update…")).toBeVisible();
      await observeFrames(scroller);
      await expect(jump).toHaveCount(0);
    } finally { release(); }
    const body = scroller.locator("[data-tool-field]");
    await expect(body).toHaveText(text);
    await expect(body).not.toBeInViewport();
    await observeFrames(scroller);
    if (changed) await expect(jump).toBeVisible();
    else await expect(jump).toHaveCount(0);
  });
}

for (const retire of ["replace", "collapse"]) {
  test(`a delayed update cannot replay after ${retire}`, async ({ page }) => {
    const { scroller, jump, original, step, delayUpdate, update } = await pausedRead(page, "saved");
    const delayed = "New output from an earlier request";
    const release = await delayUpdate(9, delayed);
    const toggle = () => step.evaluate(button => (button as HTMLButtonElement).click());
    try {
      await expect(scroller.getByText("Loading saved update…")).toBeVisible();
      await observeFrames(scroller);
      if (retire === "replace") {
        update(10, original);
        await expect(scroller.locator("[data-tool-field]")).toHaveText(original);
      } else {
        await toggle();
        await expect(step).toHaveAttribute("aria-expanded", "false");
      }
      await observeFrames(scroller);
    } finally { release(); }
    if (retire === "collapse") await toggle();
    const body = scroller.locator("[data-tool-field]");
    await expect(body).toHaveText(retire === "replace" ? original : delayed);
    await expect(body).not.toBeInViewport();
    await observeFrames(scroller);
    await expect(jump).toHaveCount(0);
    update(retire === "replace" ? 11 : 10, "Next output");
    await expect(jump).toBeVisible();
  });
}

test("a step compares incoming patches against the saved text already read", async ({ page }) => {
  const { scroller, jump, original, update } = await pausedRead(page, "saved");
  update(9, original, 1000);
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  update(10, original, 1200);
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  update(11, original + " changed", 1200);
  await expect(jump).toBeVisible();
});

for (const automatic of [false, true]) {
  test(`a late correction splits a group without moving open readers to other steps (automatic=${automatic})`, async ({ page }) => {
    const { scroller, send } = await openChat(page, 4, [], { backend: "antigravity-cli" });
    const calls = Array.from({ length: 5 }, (_, i) => ({ runtime_metadata: { ...acpMetadata, tool_call_id: `call-${i}` },
      tool_use_id: `read-${i}`, tool: "read_file" }));
    const _acp = { version: 1, kind: "read", status: "completed" };
    let seq = 5;
    for (const [i, call] of calls.entries()) {
      send({ ...call, type: "tool_use", seq: seq++, input: { _acp } });
      if (automatic && i === 0) await scroller.getByRole("button", { name: /read_file/ }).focus();
      send({ ...call, type: "tool_result", seq: seq++, output: `Read passage ${i}`, is_error: false, tool_input: { _acp } });
    }
    const group = scroller.getByRole("button", { name: "Read 5" });
    const members = scroller.getByRole("button", { name: "read_file", exact: true });
    if (!automatic) {
      await group.click();
      await members.first().click();
    }
    await expect(group).toHaveAttribute("aria-expanded", "true");
    await members.last().click();
    const passage = scroller.getByText("Read passage 4");
    await expect(passage).toBeVisible();
    await passage.scrollIntoViewIfNeeded();
    await observeFrames(scroller);
    const selected = await selectLiveWords(passage, /passage/);
    const node = await page.evaluateHandle(() => document.getSelection()!.anchorNode!);
    send({ ...calls[2], type: "tool_patch", seq, tool_input: { _acp }, content: { mode: "update", name: "search_file" } });
    await expect(scroller.getByRole("button", { name: "Read 2" })).toHaveCount(2);
    await expect(scroller.getByText(/^Read passage/)).toHaveText(["Read passage 0", "Read passage 4"]);
    await expectSavedSelection(passage, selected);
    expect(await node.evaluate(text => text.isConnected && text === document.getSelection()?.anchorNode)).toBe(true);
    await expect(scroller.getByRole("button", { name: "search_file" })).toHaveAttribute("aria-expanded", "false");
  });
}

test.describe("touch step details", () => {
  test.use({ hasTouch: true, viewport: { width: 390, height: 800 } });
  test("long arguments, retry and saved head and tail stay readable under zoom and keyboard resize", async ({ page, context }) => {
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    const { scroller, send } = await openChat(page, 4, [], { backend: "antigravity-cli" });
    const call = { runtime_metadata: { ...acpMetadata, tool_call_id: "log" }, tool_use_id: "log", tool: "read_file" };
    const _acp = { version: 1, kind: "read", status: "completed" };
    const detail_ref = "/api/sessions/follow-output/messages/6";
    const path = "/workspace/" + "long/path/".repeat(50) + "log.txt";
    const text = "Saved first line\n[... 中段已省略 ...]\nSaved last line";
    let reads = 0;
    await mockChatGet(page, detail_ref + "?view=browser", route => {
      if (!reads++) return route.fulfill({ status: 503 });
      return route.fulfill({ json: { ...call, type: "tool_patch", role: "tool", seq: 6,
        tool_input: { _acp, output_capture: { content: { state: "head_tail", received_chars: 1031, omitted_chars: 1000 } } },
        content: { mode: "update", content: [{ type: "content", content: { type: "text", text } }] } } });
    });
    send({ ...call, type: "tool_use", seq: 5, input: { _acp, Path: path, note: "multiple\nlines" } });
    send({ ...call, type: "tool_patch", seq: 6, body_state: "preview", detail_ref,
      tool_patch_omitted: ["content"], tool_input: { _acp }, content: { mode: "update" } });
    send({ ...call, type: "tool_result", seq: 7, output: "", is_error: false, tool_input: { _acp, acp_output: "content" } });
    const step = scroller.getByRole("button", { name: /read_file/ });
    await expect(step).toBeInViewport();
    expect((await step.boundingBox())!.height).toBeGreaterThanOrEqual(44);
    await step.tap();
    const retry = scroller.getByRole("button", { name: "Retry saved update" });
    await expect(retry).toBeVisible();
    expect((await retry.boundingBox())!.height).toBeGreaterThanOrEqual(44);
    await retry.tap();
    const log = scroller.getByText(text, { exact: true });
    await expect(log).toBeVisible();
    await expect(scroller).toContainText("1000 of 1031 characters omitted from saved content");
    await expect(scroller).toContainText(path);
    await scroller.evaluate(element => { element.style.zoom = "1.25"; });
    await page.locator(".chat-input-bar textarea").focus();
    // Headless Chromium has no OS keyboard. Apply the resulting shorter layout viewport.
    await page.setViewportSize({ width: 390, height: 450 });
    await log.scrollIntoViewIfNeeded();
    await log.evaluate(element => document.getSelection()!.selectAllChildren(element));
    await page.keyboard.press("Control+c");
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(text);
    await expect(step).toHaveAttribute("aria-expanded", "true");
    expect(await scroller.evaluate(element => element.scrollWidth <= element.clientWidth &&
      document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    await step.tap();
    await expect(step).toBeFocused();
    await expect(log).toHaveCount(0);
    expect(reads).toBe(2);
  });
});

test("grouped ACP reads preserve selected text including literal escapes", async ({ page }) => {
  const { scroller, send } = await openChat(page, 4, [], { backend: "antigravity-cli" });
  const text = "literal \\n\n  second line";
  let seq = 5;
  for (const id of ["first", "second"]) {
    const common = { runtime_metadata: { ...acpMetadata, tool_call_id: id }, tool_use_id: id, tool: "read_file" };
    const _acp = { version: 1, kind: "read", status: "completed" };
    send({ ...common, type: "tool_use", seq: seq++, input: { _acp: { ..._acp, status: "in_progress" } } });
    send({ ...common, type: "tool_patch", seq: seq++, tool_input: { _acp }, content: { mode: "update",
      content: [{ type: "content", content: { type: "text", text: id === "first" ? text : "other" } }] } });
    send({ ...common, type: "tool_result", seq: seq++, output: "", is_error: false,
      tool_input: { acp_output: "content", _acp } });
  }
  const group = scroller.getByRole("button", { name: "Read 2" });
  await group.click();
  const member = scroller.getByRole("button", { name: "read_file", exact: true }).first();
  await member.click();
  const selected = await scroller.locator(".msg-tool-result [data-tool-field=content]").evaluate(body => {
    const selection = window.getSelection()!;
    selection.selectAllChildren(body);
    return selection.toString();
  });
  expect(selected).toBe(text);
  await expect(member).toHaveAttribute("aria-expanded", "true");
  await expect(group).toHaveAttribute("aria-expanded", "true");
});

test("saved ACP edit reads only its change and keeps manual expansion out of Jump to latest", async ({ page }) => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "edit", record: {
    version: 1, source: { kind: "acp", session_id: "root", root_session_id: "root" },
  } };
  const common = { runtime_metadata, tool_use_id: "edit", tool: "edit_file" };
  const path = "/api/sessions/follow-output/messages/";
  const reads: string[] = [];
  const { scroller, send } = await openChat(page, 40, [], { beforeSelect: async () => {
    await mockChatHttp(page, url => url.pathname.startsWith(path), async route => {
      const url = new URL(route.request().url());
      reads.push(url.pathname + url.search);
      if (url.pathname !== path + "44") return route.fulfill({ status: 404 });
      const prefix = "start\n".repeat(8000);
      await route.fulfill({ json: { ...common, type: "tool_patch", role: "tool", seq: 44,
        content: { mode: "update", raw_output: {}, content: [
          { type: "diff", path: "/saved.ts", oldText: prefix + "before", newText: prefix + "after" },
        ] } } });
    });
  } });
  await expect(scroller.getByText("Saved row 40", { exact: true })).toBeVisible();
  send({ type: "tool_result", seq: 41, output: "Reading\n".repeat(100) });
  await scroller.locator(".msg-tool-result .tool-header").click();
  await expect(scroller.locator(".tool-detail")).toBeVisible();
  const parked = await scroller.evaluate(element => element.scrollTop);
  send({ ...common, type: "tool_use", seq: 42, input: {} });
  send({ ...common, type: "tool_patch", seq: 43, body_state: "preview", detail_ref: path + "43",
    tool_patch_omitted: ["raw_input"], content: { mode: "update" } });
  send({ ...common, type: "tool_patch", seq: 44, body_state: "preview", detail_ref: path + "44",
    tool_patch_omitted: ["content"], content: { mode: "update", raw_output: {} } });
  send({ ...common, type: "tool_result", seq: 45, output: "", is_error: false,
    tool_input: { acp_output: "raw_output", _acp: { status: "completed" } } });
  const header = scroller.locator(".msg-tool-result .tool-header").nth(1);
  await expect(header).toBeAttached();
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await observeScrollPosition(scroller, parked);
  await expect(jump).toHaveCount(0);
  expect(reads).toEqual([]);
  await header.evaluate(element => (element as HTMLButtonElement).click());
  await expect(scroller.getByText("+ after", { exact: true })).toBeAttached();
  await observeScrollPosition(scroller, parked);
  await expect(jump).toHaveCount(0);
  expect(reads).toEqual([path + "44?view=browser"]);
});

for (const delivery of ["live patch", "delayed context", "after empty success", "already expanded", "empty stdout"] as const) {
test(`saved ACP tool output outside an expanded reading view offers Jump to latest (${delivery})`, async ({ page }) => {
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const opening = { type: "tool_use", role: "assistant", seq: 42, tool_name: "Read", tool_use_id: "call", runtime_metadata };
  const patch = { type: "tool_patch", role: "tool", seq: 43, tool_use_id: "call", runtime_metadata,
    content: { mode: "update", raw_output: "A saved ACP tool result" } };
  const settled = { type: "tool_result", role: "tool", seq: 44, tool_use_id: "call", runtime_metadata,
    content: "", tool_input: { acp_output: "raw_output" } };
  let releaseContext!: () => void;
  const contextReady = new Promise<void>((resolve) => { releaseContext = resolve; });
  const { scroller, send } = await openChat(page, 40, [], { beforeSelect: async () => {
    await mockChatHttp(page, (url) => /\/messages\/(43|44)\/tool-context$/.test(url.pathname), async (route) => {
      const update = new URL(route.request().url()).pathname.endsWith("/43/tool-context");
      if (delivery === "delayed context") await contextReady;
      await route.fulfill({ json: { message: update ? patch : settled,
        predecessors: update ? [opening] : [opening, patch], references: [] } });
    });
  } });
  await expect(scroller.getByText("Saved row 40", { exact: true })).toBeVisible();
  send({ type: "tool_result", seq: 41, output: Array.from({ length: 100 }, (_, index) => `Reading line ${index}`).join("\n") });
  const reading = scroller.locator(".msg-tool-result").first();
  await reading.locator(".tool-header").click();
  await expect(reading.locator(".tool-detail")).toBeVisible();
  const parked = await scroller.evaluate((element) => element.scrollTop);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);
  try {
    if (delivery === "already expanded") {
      send({ ...opening, tool: "update_steps", input: {} });
      send({ ...settled, seq: 43, output: "", tool_input: { acp_output: "content" } });
      const card = scroller.locator(".msg-tool-result").nth(1);
      // Activate without bringing the offscreen result into the reading viewport.
      await card.locator(".tool-header").evaluate(element => (element as HTMLButtonElement).click());
      await expect(card.locator(".tool-detail")).toHaveText("Tool did not report output.");
      await observeScrollPosition(scroller, parked);
      await expect(jump).toHaveCount(0);
      send({ ...patch, seq: 44 });
      await expect(card.locator(".tool-detail")).toHaveText("A saved ACP tool result");
    } else if (delivery === "after empty success") {
      send({ ...opening, tool: "update_steps", input: {} });
      send({ ...settled, seq: 43, output: "", is_error: false,
        tool_input: { acp_output: "content", _acp: { status: "completed" } } });
      await expect(scroller.getByRole("button", { name: /update_steps.*Completed/ })).toBeAttached();
      await observeScrollPosition(scroller, parked);
      await expect(jump).toHaveCount(0);
      send({ ...patch, seq: 44 });
    } else if (delivery === "empty stdout") {
      send({ ...opening, tool: "run_command", input: {} });
      send({ ...patch, content: { mode: "update", raw_output: { output: "" },
        content: [{ type: "text", text: "A saved ACP tool result" }] } });
      send({ ...settled, output: settled.content });
    } else if (delivery === "live patch") {
      send({ ...opening, tool: opening.tool_name });
      send(patch);
      send({ ...settled, output: settled.content });
    } else {
      const contextRequest = page.waitForRequest((request) => request.url().endsWith("/44/tool-context"));
      send({ ...settled, output: settled.content });
      await contextRequest;
      await expect(jump).toHaveCount(0);
      releaseContext();
      await expect(scroller.getByText("A saved ACP tool result")).toBeAttached();
    }
    await expect(jump).toBeVisible();
    await observeScrollPosition(scroller, parked);
    await jump.click();
    await expect(scroller.getByText("A saved ACP tool result")).toBeInViewport();
    await expect(jump).toHaveCount(0);
  } finally {
    releaseContext();
  }
});
}

for (const scenario of ["only the placeholder", "stdout", "new text after a local read", "identical text after a local read"] as const) {
test(`saved ACP expanded command measures output when ${scenario} crosses the edge`, async ({ page }) => {
  const { scroller, send } = await openChat(page);
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call", record: {
    version: 1, source: { kind: "acp", session_id: "root", root_session_id: "root" },
  } };
  const call = { tool_use_id: "call", runtime_metadata, tool: "run_command" };
  send({ ...call, type: "tool_use", seq: 41, input: {} });
  // Pause before settlement, keeping the update history above the result closed.
  const invocation = scroller.getByRole("button", { name: /run_command/ });
  await invocation.click();
  await invocation.click();
  const manual = scenario.endsWith("local read");
  const path = "/api/sessions/follow-output/messages/42";
  const stdout = "Saved stdout";
  let reads = 0;
  if (manual) {
    await mockChatGet(page, path + "?view=browser", async route => {
      reads++;
      await route.fulfill({ json: { ...call, type: "tool_patch", role: "tool", seq: 42,
        content: { mode: "update", raw_output: { output: stdout } } } });
    });
    send({ ...call, type: "tool_patch", seq: 42, body_state: "preview", detail_ref: path,
      tool_patch_omitted: ["raw_output"], content: { mode: "update" } });
  }
  send({ ...call, type: "tool_result", seq: manual ? 43 : 42, output: "", tool_input: { acp_output: "raw_output" } });
  const card = scroller.locator(".msg-tool-result");
  await card.locator(".tool-header").click();
  const detail = card.locator(".tool-detail");
  await expect(detail).toHaveText(manual ? stdout : "Tool did not report output.");
  await observeFrames(scroller);
  const parked = await scroller.evaluate(element => {
    const body = element.querySelector(".msg-tool-result .tool-detail")!;
    element.scrollTop += body.getBoundingClientRect().bottom - element.getBoundingClientRect().bottom - 3;
    return element.scrollTop;
  });
  await observeScrollPosition(scroller, parked);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);
  if (manual) {
    const content = [{ type: "text", text: scenario.startsWith("identical") ? stdout : "New text" }];
    const patch = { ...call, type: "tool_patch", seq: 44, content: { mode: "update", content } };
    send(patch);
    await expect(detail).toHaveText(stdout + "\n\n" + content[0].text);
    await observeScrollPosition(scroller, parked);
    const outside = await detail.evaluate(body => {
      const range = document.createRange();
      range.selectNodeContents(body);
      const boxes = Array.from(range.getClientRects()).filter(box => box.width);
      const edge = body.closest(".chat-messages")!.getBoundingClientRect().bottom;
      return { first: boxes[0].bottom > edge, last: boxes.at(-1)!.top > edge };
    });
    expect(outside).toEqual({ first: false, last: true });
    await expect(jump).toBeVisible();
    await jump.click();
    await expect(jump).toHaveCount(0);
    send(patch);
    await observeFrames(scroller);
    await expect(jump).toHaveCount(0);
    expect(reads).toBe(1);
    return;
  }
  const overflow = scenario === "stdout";
  const output = overflow ? "Saved stdout\nSecond line\nThird line" : stdout;
  send({ ...call, type: "tool_patch", seq: 43, body_state: "preview", tool_patch_omitted: ["content"],
    detail_ref: "/api/sessions/follow-output/messages/43", content: { mode: "update", raw_output: { output } } });
  await expect(detail).toContainText("available in the saved update");
  await observeScrollPosition(scroller, parked);
  const geometry = await detail.evaluate((body, output) => {
    const range = document.createRange();
    const first = document.createTreeWalker(body, NodeFilter.SHOW_TEXT).nextNode()!;
    range.setStart(first, 0);
    range.setEnd(first, output.length);
    const edge = body.closest(".chat-messages")!.getBoundingClientRect().bottom;
    return { stdoutOutside: range.getBoundingClientRect().bottom > edge, detailOutside: body.getBoundingClientRect().bottom > edge };
  }, output);
  expect(geometry).toEqual({ stdoutOutside: overflow, detailOutside: true });
  await expect(jump).toHaveCount(overflow ? 1 : 0);
});
}

for (const activation of ["mouse", "keyboard"] as const) {
test(`expanding a saved tool with ${activation} at the bottom preserves reading through new output`, async ({ page }) => {
  const { scroller, send, output, gap } = await openChat(page);
  send({ type: "tool_result", seq: 41, output: Array.from({ length: 100 }, (_, index) => `Reading line ${index}`).join("\n") });
  const result = scroller.locator(".msg-tool-result");
  const header = result.locator(".tool-header");
  await expect(header).toBeInViewport({ ratio: 1 });
  await expect.poll(gap).toBeLessThanOrEqual(2);
  const movement = await trackTop(header);
  if (activation === "mouse") await header.click();
  else { await header.focus(); await page.keyboard.press("Enter"); }
  await expect(result.locator(".tool-detail")).toBeVisible();
  await observeFrames(scroller);
  expect(await movement.evaluate((tracker) => tracker.stop())).toBeLessThanOrEqual(2);
  await movement.dispose();
  const position = await scroller.evaluate((element) => element.scrollTop);
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);
  send({ type: "assistant_delta", content: output("While reading tool details") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("While reading tool details line 12");
  await observeScrollPosition(scroller, position);
  await expect(jump).toBeVisible();
  await scroller.hover({ position: { x: 5, y: 20 } });
  await page.mouse.wheel(0, 100000);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  send({ type: "assistant_delta", content: output("Following after reading tool details") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("Following after reading tool details line 12");
  await expect.poll(gap).toBeLessThanOrEqual(2);
});
}

test("loading full reply details preserves reading while the response and new output arrive", async ({ page }) => {
  const { scroller, gap, send, output } = await openChat(page);
  let release!: () => void;
  const body = new Promise<void>((resolve) => { release = resolve; });
  const reference = "/api/sessions/follow-output/messages/41";
  await mockChatGet(page, `${reference}?view=browser`, async (route) => {
    await body;
    await route.fulfill({ json: { role: "assistant", type: "text", seq: 41,
      content: Array.from({ length: 40 }, (_, index) => `Complete reply paragraph ${index}`).join("\n\n") } });
  });
  try {
    send({ type: "assistant_text", seq: 41, content: "Preview of the saved reply", body_state: "preview", detail_ref: reference });
    const row = scroller.locator('[data-message-key="message:41"]');
    await expect(row).toContainText("Preview of the saved reply");
    await expect(row).toBeInViewport({ ratio: 1 });
    await expect.poll(gap).toBeLessThanOrEqual(2);
    const movement = await trackTop(row);
    await row.getByRole("button", { name: "View full message" }).click();
    await expect(row.getByRole("status")).toHaveText("Loading full message…");
    send({ type: "assistant_delta", content: output("While loading details") });
    await expect(scroller.getByTestId("streaming-text")).toContainText("While loading details line 12");
    await observeFrames(scroller);
    release();
    await expect(row).toContainText("Complete reply paragraph 39");
    await observeFrames(scroller);
    expect(await movement.evaluate((tracker) => tracker.stop())).toBeLessThanOrEqual(2);
    await movement.dispose();
  } finally { release(); }
});

test("only readable new text from a helper answer offers a return", async ({ page }) => {
  await mockHelperDetails(page, 6);
  const { scroller, send } = await openChat(page, 4);
  send({ type: "tool_result", seq: 5, output: "Tool output to read" });
  send({ type: "subagent", ...helper, seq: 6 });
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  const toggle = scroller.getByRole("button", { name: /Helper Reading/ });
  const workingAnswer = scroller.locator(".subagent-summary");
  const runtime_metadata = identity("helper", "item");
  await scroller.locator(".msg-tool-result .tool-header").click();
  await expect(scroller.getByText("Tool output to read", { exact: true })).toBeInViewport();

  send({ type: "assistant_delta", runtime_metadata, content: "Helper answer starts here.\n".repeat(35) });
  const secondItem = identity("helper", "second-item");
  send({ type: "assistant_delta", runtime_metadata: secondItem, content: "Another live helper item" });
  await expect(workingAnswer).not.toContainText("Helper answer starts here.");
  await expect(workingAnswer).toContainText("Another live helper item");
  await expect(workingAnswer).toBeInViewport({ ratio: 1 });
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);

  await toggle.click();
  await expect(scroller.locator(".subagent-detail")).toBeVisible();
  const movement = await trackTop(toggle);
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  send({ type: "assistant_text", seq: 7, runtime_metadata: secondItem, content: "Another live helper item" });
  await expect(workingAnswer).toHaveText(/^Another live helper item.*Helper answer starts here/s);
  await observeFrames(scroller);
  await expect(jump).toHaveCount(0);
  send({ type: "assistant_delta", runtime_metadata, content: "The new helper conclusion" });
  await expect(workingAnswer).toContainText("The new helper conclusion");
  await expect(jump).toBeVisible();
  expect(await movement.evaluate((tracker) => tracker.stop())).toBeLessThanOrEqual(2);
  await movement.dispose();
  await jump.click();
  await expect(scroller).toBeFocused();
  await expect.poll(() => workingAnswer.evaluate((body) => {
    const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
    let node = walker.nextNode();
    while (node && !node.textContent?.includes("The new helper conclusion")) node = walker.nextNode();
    if (!node) return false;
    const range = document.createRange();
    range.setStart(node, node.textContent!.lastIndexOf("The new helper conclusion"));
    range.setEnd(node, node.textContent!.length);
    const line = range.getBoundingClientRect();
    const view = body.closest(".chat-messages")!.getBoundingClientRect();
    return line.height > 0 && line.top >= view.top && line.bottom <= view.bottom;
  })).toBe(true);
});

for (const item of ["first", "second"] as const) {
test(`a helper keeps its selected ${item} item when the first grows and the second is saved`, async ({ page }) => {
  await mockHelperDetails(page, 5);
  const { scroller, send } = await openChat(page, 4);
  const first = identity("helper", "first-answer");
  const second = identity("helper", "second-answer");
  send({ type: "subagent", ...helper, seq: 5 });
  await scroller.getByRole("button", { name: /Helper Reading/ }).click();
  send({ type: "assistant_delta", runtime_metadata: first, content: "The first helper text" });
  send({ type: "assistant_delta", runtime_metadata: second, content: "The second helper text" });
  const answer = scroller.locator(".subagent-summary");
  await expect(answer).toContainText("The second helper text");
  const phrase = `${item} helper`;
  await answer.evaluate((element, phrase) => {
    const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const index = node.textContent!.indexOf(phrase);
      if (index < 0) continue;
      const range = document.createRange();
      range.setStart(node, index);
      range.setEnd(node, index + phrase.length);
      const selection = window.getSelection()!;
      selection.removeAllRanges();
      selection.addRange(range);
      return;
    }
    throw new Error("Helper output was not mounted");
  }, phrase);
  const selected = () => page.evaluate(() => window.getSelection()?.toString());
  expect(await selected()).toBe(phrase);
  send({ type: "assistant_delta", runtime_metadata: first, content: " grows." });
  await expect(answer).toContainText("The first helper text grows.");
  expect(await selected()).toBe(phrase);
  send({ type: "assistant_text", seq: 6, runtime_metadata: { ...second, native: { ...second.native!, phase: "final_answer" } },
    content: "The second helper text" });
  await expect(answer).toHaveText(/^The second helper text\s*Observed output\s*The first helper text grows\.$/);
  await observeFrames(scroller);
  await expect(page.getByRole("button", { name: "Jump to latest", exact: true })).toHaveCount(0);
  await expectSavedSelection(answer, { text: phrase });
  const third = identity("helper", "third-answer");
  send({ type: "assistant_text", seq: 7, runtime_metadata: { ...third, native: { ...third.native!, phase: "final_answer" } },
    content: "Another final" });
  await expect(answer).toHaveText(/^The second helper text\s*Another final\s*Observed output\s*The first helper text grows\.$/);
  await expectSavedSelection(answer, { text: phrase });
});
}

test("a late wait and a failed detail read stay with the original assistant round", async ({ page }) => {
  const spawn = { ...identity("root", "spawn"), tool_call_id: "spawn-many" };
  const receivers = ["first", "second"];
  const status = (seq: number, thread: string, turn: string, finished = false): Message => {
    const firstRound = turn === "one";
    const source = { ...identity(thread, "status").native!, item_id: null, turn_id: turn, parent_thread_id: "root" };
    const call = firstRound ? spawn.tool_call_id : null;
    return { role: "system", type: "native_subagent", seq, runtime_metadata: {
      request_id: "request", attempt_id: "attempt", native: source, tool_call_id: call,
    }, tool_input: {
      name: thread, task_id: thread, native_thread_id: thread, native_turn_id: turn,
      status: finished ? "completed" : "running", tool_call_id: call, parent_thread_id: "root",
      card_id: JSON.stringify(firstRound ? ["request", "attempt", thread, "root", "turn", "spawn"] :
        ["request", "attempt", thread, turn]),
    } };
  };
  const messages: Message[] = [
    { role: "assistant", type: "tool_use", seq: 1, tool_name: "spawnAgent", runtime_metadata: spawn,
      tool_input: { threadId: "root", turnId: "turn", item: { type: "collabAgentToolCall", id: "spawn", tool: "spawnAgent",
        senderThreadId: "root", receiverThreadIds: receivers, agentsStates: {}, status: "inProgress", prompt: "Review invoices" } } },
    { role: "assistant", type: "text", seq: 2, content: "Original progress", runtime_metadata: {
      ...identity("first", "body"), native: { ...identity("first", "body").native!, turn_id: "one", phase: "commentary" },
    } },
    status(3, "first", "one"), status(4, "second", "one"),
    { role: "assistant", type: "tool_use", seq: 5, tool_name: "wait", runtime_metadata: identity("root", "wait"),
      tool_input: { threadId: "root", turnId: "turn", item: { id: "wait", type: "collabAgentToolCall", tool: "wait",
        senderThreadId: "root", receiverThreadIds: receivers, status: "inProgress", agentsStates: {} } } },
    status(6, "first", "two"),
  ];
  const { scroller, send } = await openChat(page, { messages, next_message_seq: 7, oldest_loaded_seq: 1, has_more_messages: false });
  await mockChatGet(page, "/api/sessions/follow-output/native-details/3?view=browser", route =>
    route.fulfill({ status: 503, body: "" }));
  const cards = scroller.locator(".subagent-card");
  await expect(cards.locator(".subagent-name")).toHaveText(["first", "second", "first"]);
  await expect(cards.locator(".subagent-description")).toHaveText(["Review invoices", "Review invoices"]);
  await expect(cards.last().locator(".subagent-description")).toHaveCount(0);
  await expect(cards.getByText(/Parent call:|^Turn /)).toHaveCount(0);
  const activity = scroller.getByRole("button", { name: /Assistant activity/ });
  await expect(activity).toHaveCount(1);
  await expect(activity).toHaveAttribute("aria-expanded", "false");
  await expect(scroller.getByText(/spawnAgent|Wait for assistants/)).toHaveCount(0);
  await cards.first().getByRole("button").click();
  await expect(cards.first().locator(".subagent-prompt")).toHaveText("Review invoices");
  await cards.first().getByText("View saved log").click();
  await expect(cards.first().getByRole("alert")).toContainText("503");
  await cards.first().getByText("Back to summary").click();
  send({ type: "tool_result", seq: 7, tool_use_id: "wait", runtime_metadata: identity("root", "wait"),
    output: "Late parent receipt", tool_input: { native_item: { id: "wait", type: "collabAgentToolCall", tool: "wait",
      senderThreadId: "root", receiverThreadIds: receivers, status: "completed", agentsStates: { first: { status: "completed" } } } } });
  const terminal = status(8, "first", "one", true);
  send({ type: "subagent", seq: 8, ...terminal.tool_input, runtime_metadata: terminal.runtime_metadata });
  await expect(cards.locator(".subagent-status")).toHaveText(["Completed · No confirmed answer yet", "Running", "Running"]);
  await expect(cards.first().getByText("Observed output", { exact: true })).toBeVisible();
  await expect(cards.first().locator(".subagent-summary")).toHaveText("Original progress");
  await expect(cards.getByText("Result", { exact: true })).toHaveCount(0);
  await expect(scroller.getByText(/Late parent receipt/)).toHaveCount(0);
  await activity.click();
  await expect(scroller.getByText(/Wait for assistants · Returned/)).toHaveCount(1);
  await expect(scroller.getByRole("button", { name: /Create assistant · spawnAgent/ })).toBeVisible();
  await expect(cards).toHaveCount(3);
});

async function observeChatDocuments(page: Page) {
  const trace = { navigations: 0, documents: [] as { id: string; type: string; discarded: boolean }[],
    opens: 0, closes: [] as { opened: boolean; code: number }[], errors: [] as string[], sequences: [] as number[] };
  page.on("request", request => {
    if (request.isNavigationRequest() && request.frame() === page.mainFrame()) trace.navigations++;
  });
  page.on("pageerror", error => trace.errors.push(error.name));
  await page.exposeFunction("recordChatEvent", (event: { document?: typeof trace.documents[number]; open?: boolean;
    close?: typeof trace.closes[number]; error?: string; seq?: number }) => {
    if (event.document) trace.documents.push(event.document);
    if (event.open) trace.opens++;
    if (event.close !== undefined) trace.closes.push(event.close);
    if (event.error) trace.errors.push(event.error);
    if (event.seq !== undefined) trace.sequences.push(event.seq);
  });
  await page.addInitScript(() => {
    if (window !== window.top) return;
    const record = (window as unknown as { recordChatEvent: (event: object) => void }).recordChatEvent;
    document.addEventListener("readystatechange", () => {
      const [navigation] = performance.getEntriesByType("navigation") as PerformanceNavigationTiming[];
      record({ document: { id: crypto.randomUUID(), type: navigation.type,
        discarded: "wasDiscarded" in document ? document.wasDiscarded : null } });
      // Install after the mock transport but before the application's module scripts.
      window.WebSocket = class extends WebSocket {
        constructor(url: string | URL, protocols?: string | string[]) {
          super(url, protocols);
          if (new URL(url, location.href).pathname !== "/ws") return;
          let opened = false;
          this.addEventListener("open", () => { opened = true; record({ open: true }); });
          this.addEventListener("close", event => record({ close: { opened, code: event.code } }));
          this.addEventListener("error", event => record({ error: event.type }));
          this.addEventListener("message", event => {
            const { seq } = JSON.parse(event.data);
            if (typeof seq === "number") record({ seq });
          });
        }
      };
    }, { once: true });
  });
  return trace;
}

for (const mode of ["online", "socket reconnect", "manual reload"] as const) {
  test(`five same-name dispatches keep one submitted turn through ${mode}`, async ({ page }, info) => {
    const trace = await observeChatDocuments(page);
    const submissions: MockSubmission[] = [];
    const saved: ChatSnapshot = { messages: [], active_attempt: null, next_message_seq: 0, oldest_loaded_seq: null, has_more_messages: false };
    const { scroller, session, send, replaceOnReconnect } = await openChat(page, saved, [],
      { backend: "antigravity-cli", submit: message => submissions.push(message) });
    const prompt = "Read the five sections";
    const composer = page.locator(".chat-input-bar textarea");
    await composer.fill(prompt);
    await composer.press("Enter");
    await expect.poll(() => submissions.map(message => message.content)).toEqual([prompt]);
    const { client_request_id } = submissions[0];
    const scope = { request_id: "accepted-" + client_request_id, attempt_id: "reading" };
    const save = (row: MessageInput, event: Record<string, unknown>) => {
      const seq = saved.next_message_seq++;
      saved.oldest_loaded_seq ??= seq;
      saved.messages.push({ ...row, seq });
      send({ ...event, seq, runtime_metadata: row.runtime_metadata });
    };
    send({ type: "submission", client_request_id, request_id: scope.request_id, accepted: true });
    saved.active_attempt = scope;
    const request = { request_context: { request_id: scope.request_id, source: "human" } };
    save({ role: "user", type: "text", content: prompt, tool_input: request },
      { type: "user_message", content: prompt, request_id: scope.request_id, tool_input: request });
    send({ type: "dispatch_state", dispatch_state: dispatchFor(saved).dispatch_state });
    send({ type: "status", status: "running" });
    send({ type: "attempt_started", ...scope });
    const call = (id: string) => ({ tool_use_id: "connection:" + id, runtime_metadata: { ...scope, tool_call_id: id,
      record: { version: 1 as const, source: { kind: "acp" as const, root_session_id: "root", session_id: "root" } } } });
    const readers = Array.from({ length: 5 }, (_, index) => {
      const id = "reader-" + index;
      const tool = call(id);
      const input = { Role: "Reader " + index, TypeName: "research", Prompt: "Check section " + index };
      const details = { card_id: id, task_id: id, tool_call_id: id, tool_use_id: tool.tool_use_id,
        name: input.Role, description: input.Prompt, acp_type: input.TypeName, acp_dispatch: [] };
      const observe = (status: string) => save({ role: "system", type: "native_subagent", runtime_metadata: scope,
        acp_subagent_invocation: true, tool_input: { ...details, status } },
      { type: "subagent", ...details, status, acp_subagent_invocation: true });
      save({ ...tool, role: "assistant", type: "tool_use", tool_name: "invoke_subagent", tool_input: input },
        { type: "tool_use", tool: "invoke_subagent", tool_use_id: tool.tool_use_id, input });
      observe("running");
      return { tool, observe, name: input.Role };
    });
    const start = (tool: "run_command" | "command_status", input: Record<string, unknown>) => {
      const command = call(tool);
      save({ ...command, role: "assistant", type: "tool_use", tool_name: tool, tool_input: input },
        { type: "tool_use", tool, tool_use_id: command.tool_use_id, input });
      return {
        update(raw_output: Record<string, unknown>) {
          const content = { mode: "update", raw_output };
          save({ ...command, role: "tool", type: "tool_patch", content },
            { type: "tool_patch", tool_use_id: command.tool_use_id, content });
        },
        finish() {
          const tool_input = { acp_output: "raw_output" };
          save({ ...command, role: "tool", type: "tool_result", tool_name: tool, content: "", tool_input, is_error: false },
            { type: "tool_result", tool, tool_use_id: command.tool_use_id, output: "", tool_input, is_error: false });
        },
      };
    };
    const launch = start("run_command", { CommandLine: "echo progress", WaitMsBeforeAsync: 100 });
    launch.update({ command_id: "job" });
    launch.finish();
    const results = scroller.locator(".msg-tool-result");
    await results.locator(".tool-header").click();
    await expect(results.locator(".tool-detail")).toContainText('"command_id": "job"');
    const cards = scroller.locator(".subagent-card");
    const dispatched = new Set<string>();
    const expectDispatches = () => expect.poll(() => cards.evaluateAll(nodes => nodes.map(node => [
      node.querySelector(".subagent-name")?.textContent, node.querySelector(".subagent-status")?.textContent,
    ]).sort())).toEqual(readers.map(({ name }) => [name,
      dispatched.has(name) ? "Dispatched · Child unconfirmed" : "Dispatching"]));
    await expectDispatches();
    await observeFrames(scroller);
    const original = trace.documents[0];
    if (mode !== "online") {
      const read = page.waitForResponse(response => new URL(response.url()).pathname === "/api/sessions/" + session.id && response.ok());
      if (mode === "manual reload") {
        await page.reload();
        await page.locator(".agent-item", { hasText: "Octo" }).click();
        await page.locator(".session-item", { hasText: session.name }).click();
      } else replaceOnReconnect(saved);
      await read;
    }
    const turn = () => page.evaluate(async id => {
      const path = "/src/stores/sessionStore.ts";
      const { useSessionStore }: typeof import("../src/stores/sessionStore") = await import(path);
      const state = useSessionStore.getState();
      const rows = state.messages[id] ?? [];
      return { active: state.activeAttempts[id] ?? null,
        inputs: rows.filter(row => row.role === "user").map(row => row.tool_input?.request_context),
        outcomes: rows.filter(row => row.type === "result").map(row => row.outcome?.request_id) };
    }, session.id);
    await expect.poll(turn).toEqual({ active: scope, inputs: [request.request_context], outcomes: [] });
    await expectDispatches();
    const poll = start("command_status", { CommandId: "job" });
    const query = scroller.locator(".msg-tool").filter({ hasText: "command_status" });
    await query.locator(".tool-header").click();
    poll.update({ command_id: "job", output: "Halfway" });
    await expect(query.locator(".tool-detail").filter({ hasText: "Halfway" })).toBeVisible();
    await expect(results).toHaveCount(1);
    poll.update({ command_id: "job", output: "Finished", exit_code: 0 });
    poll.finish();
    await expect(results).toHaveCount(2);
    await results.last().locator(".tool-header").click();
    await expect(results.last().locator(".tool-detail")).toContainText("Finished");
    for (const { tool, name, observe } of readers.toReversed()) {
      save({ ...tool, role: "tool", type: "tool_result", tool_name: "invoke_subagent", content: name },
        { type: "tool_result", tool: "invoke_subagent", tool_use_id: tool.tool_use_id, output: name });
      dispatched.add(name);
      await expectDispatches();
      observe("unknown");
    }
    const content = { kind: "outcome", operation: "message", status: "success", request_id: scope.request_id };
    const terminal = { type: "result", terminal: true, ...scope, content };
    save({ role: "system", type: "result", content, tool_input: { attempt_context: scope } }, terminal);
    saved.active_attempt = null;
    send({ type: "dispatch_state", dispatch_state: dispatchFor(saved).dispatch_state });
    send({ type: "status", status: "idle" });
    await expect(scroller.locator(".result-badge")).toHaveText("Done");
    const restored = await page.evaluate(async id => {
      const path = "/src/lib/hydrateSession.ts";
      const { loadSessionSnapshots }: typeof import("../src/lib/hydrateSession") = await import(path);
      return loadSessionSnapshots(id, { fresh: true });
    }, session.id);
    expect(restored).toMatchObject({ active_attempt: null, dispatch_state: { active_request_id: null } });
    send({ ...terminal, seq: saved.next_message_seq - 1 });
    await observeFrames(scroller);
    await info.attach("document and socket events", { body: JSON.stringify(trace), contentType: "application/json" });
    await expect.poll(turn).toEqual({ active: null, inputs: [request.request_context], outcomes: [scope.request_id] });
    await expect(scroller.locator(".result-badge")).toHaveText("Done");
    await expect(scroller.getByText(prompt, { exact: true })).toHaveCount(1);
    await expectDispatches();
    expect(submissions).toEqual([{ content: prompt, client_request_id }]);
    expect(trace.errors).toEqual([]);
    expect(trace.documents.map(doc => doc.type)).toEqual(mode === "manual reload" ? ["navigate", "reload"] : ["navigate"]);
    expect(trace.documents.every(doc => doc.discarded === false)).toBe(true);
    expect(trace.navigations).toBe(trace.documents.length);
    expect(trace.documents.at(-1)?.id === original.id).toBe(mode !== "manual reload");
    expect(trace.opens).toBe(mode === "online" ? 1 : 2);
    // StrictMode can retire an unopened socket while mounting the chat.
    if (mode !== "manual reload") expect(trace.closes.filter(event => event.opened).map(event => event.code))
      .toEqual(mode === "online" ? [] : [1012]);
    expect(trace.sequences).toEqual([...saved.messages.map(row => row.seq), saved.next_message_seq - 1]);
  });
}

test("AGY invocation keeps its task from live dispatch to saved history without repeating input", async ({ page }) => {
  const scope = { request_id: "request", attempt_id: "attempt" };
  const source = { kind: "acp" as const, root_session_id: "root", session_id: "root", input_group_id: "input" };
  const runtime_metadata = { ...scope, tool_call_id: "dispatch", record: { version: 1 as const, source } };
  const input = { Role: "Alpha Reader", TypeName: "research", Prompt: "Check the alpha token" };
  const invocation = { card_id: "dispatch", task_id: "dispatch", tool_call_id: "dispatch", tool_use_id: "connection:call_1",
    status: "running", name: input.Role, description: input.Prompt, acp_type: input.TypeName, acp_dispatch: [] };
  let submissions = 0;
  const { scroller, send, replaceOnReconnect, session } = await openChat(page, 1, [],
    { backend: "antigravity-cli", submit: () => { submissions++; } });
  send({ type: "tool_use", seq: 2, tool: "invoke_subagent", tool_use_id: invocation.tool_use_id, runtime_metadata, input });
  send({ type: "subagent", seq: 3, ...invocation, runtime_metadata: scope, acp_subagent_invocation: true });
  const card = scroller.locator(".subagent-card");
  await expect(card.locator(".subagent-status")).toHaveText("Dispatching");
  await expect(scroller.getByText(/invoke_subagent/)).toHaveCount(0);
  const toggle = card.locator(".subagent-summary-row");
  await toggle.click();
  const task = card.locator(".subagent-prompt");
  const selected = await selectLiveWords(task, /alpha/);
  send({ type: "tool_result", seq: 4, tool: "invoke_subagent", tool_use_id: invocation.tool_use_id,
    runtime_metadata, is_error: false, output: "Launched" });
  send({ type: "subagent", seq: 5, ...invocation, status: "unknown", runtime_metadata: scope, acp_subagent_invocation: true });
  await expect(card.locator(".subagent-status")).toHaveText("Dispatched · Child unconfirmed");
  await expectSavedSelection(task, selected);
  const observed: Message = { role: "system", type: "native_subagent", seq: 3, tool_input: invocation,
    runtime_metadata: scope, acp_subagent_invocation: true };
  replaceOnReconnect({ next_message_seq: 7, oldest_loaded_seq: 1, has_more_messages: false, messages: [
    { role: "assistant", type: "text", seq: 1, content: "Saved row 1" },
    { role: "assistant", type: "tool_use", seq: 2, tool_name: "invoke_subagent", tool_input: input,
      tool_use_id: invocation.tool_use_id, runtime_metadata }, observed,
    { role: "tool", type: "tool_result", seq: 4, tool_name: "invoke_subagent", runtime_metadata,
      tool_use_id: invocation.tool_use_id, is_error: false, content: "Launched" },
    { ...observed, seq: 5, tool_input: { ...invocation, status: "unknown" } },
    { role: "assistant", type: "text", seq: 6, content: "Parent reply" },
  ] });
  await expect(scroller.getByText("Parent reply")).toBeVisible();
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await expectSavedSelection(task, selected);
  await expect(card.locator(".subagent-summary, .subagent-meta, .subagent-step")).toHaveCount(0);
  await page.reload();
  await page.locator(".agent-item", { hasText: "Octo" }).click();
  await page.locator(".session-item", { hasText: session.name }).click();
  await expect(card).toHaveCount(1);
  await expect(toggle).toContainText("Alpha Reader");
  await expect(card.locator(".subagent-status")).toHaveText("Dispatched · Child unconfirmed");
  expect(submissions).toBe(0);
});

for (const savedDetail of [false, true]) test(`AGY child retains selected ${savedDetail ? "detail" : "output"} through paging and reconnect`, async ({ page }) => {
  const pages = await mockHistoryPages(page);
  const scope = { request_id: "request", attempt_id: "attempt" };
  const origin = { kind: "acp" as const, root_session_id: "root", session_id: "root", input_group_id: "input" };
  const source = { ...origin, session_id: "reader", parent_session_id: "root" };
  const work = { card_id: "work" };
  const child: RuntimeMetadata = { ...scope, record: { version: 1, source, work } };
  const card: Message = { role: "system", type: "native_subagent", seq: 200,
    tool_input: { task_id: "reader", card_id: "work", name: "Reader", description: "Read the notes", status: "running",
      acp_dispatch_call: "dispatch" },
    runtime_metadata: { ...scope, record: { version: 1, source, work,
      observation: { status: "running", observation_status: "open", coverage: "partial", truncated: false } } } };
  const output: Message = { role: "assistant", type: "text", seq: 201, content: "Selected child output", runtime_metadata: child };
  const call: Message = { role: "assistant", type: "tool_use", seq: 196, tool_name: "invoke_subagent",
    tool_input: { Role: "Reader", TypeName: "research", Prompt: "Read the notes" },
    runtime_metadata: { ...scope, tool_call_id: "dispatch", record: { version: 1, source: origin } } };
  const dispatch: Message = { role: "system", type: "native_subagent", seq: 198,
    runtime_metadata: scope, acp_subagent_invocation: true, tool_input: { card_id: "dispatch", task_id: "dispatch",
      tool_call_id: "dispatch", status: "unknown", name: "Reader", description: "Read the notes", acp_type: "research",
      acp_root: "root", acp_dispatch: ["work"] } };
  const row = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `Tail ${seq}` });
  const detail: Message = { ...output, seq: 199, content: "Selected saved detail" };
  const latest = [...(savedDetail ? [] : [card]), output, ...Array.from({ length: 58 }, (_, i) => row(i + 202))];
  const older = [...Array.from({ length: 196 }, (_, i) => row(i)), call, { ...card, seq: 197,
    tool_input: { ...card.tool_input, acp_dispatch_call: undefined } }, dispatch, detail, ...(savedDetail ? [card] : [])];
  const anchor = savedDetail ? 201 : 200;
  let reads = 0;
  let submissions = 0;
  const { scroller, replaceOnReconnect } = await openChat(page, {
    messages: latest, next_message_seq: 260, oldest_loaded_seq: anchor, has_more_messages: true,
  }, [], { backend: "antigravity-cli", submit: () => { submissions++; } });
  await mockChatGet(page, `/api/sessions/follow-output/native-details/${anchor}?view=browser`, route => {
    reads++;
    if (savedDetail) return route.fulfill({ json: { anchor_seq: anchor,
      child: { ...card.tool_input, runtime_metadata: card.runtime_metadata }, availability: "available",
      messages: [detail, output], has_more: false, next_after_seq: 201 } });
    return route.fulfill({ status: 503, json: { detail: "Unavailable" } });
  });
  if (!savedDetail) await mockChatGet(page, "/api/sessions/follow-output/native-details/197?view=browser", route =>
    route.fulfill({ status: 503, json: { detail: "Unavailable" } }));
  await expect(scroller.getByText("Tail 259")).toBeInViewport();
  await scroller.press("Home");
  await expect.poll(() => pages.length).toBe(1);
  const toggle = scroller.locator(".subagent-summary-row");
  expect(reads).toBe(0);
  await toggle.click();
  expect(reads).toBe(0);
  if (savedDetail) await scroller.getByText("View saved log").click();
  const answer = savedDetail ? scroller.getByLabel("Saved helper details").getByText("Selected saved detail", { exact: true })
    : scroller.locator(".subagent-detail .subagent-summary");
  await expect(answer).toBeVisible();
  await observeFrames(scroller);
  const selected = await selectLiveWords(answer, /Selected/);
  const node = await answer.evaluateHandle(() => document.getSelection()!.anchorNode!);
  await pages[0].fulfill({ json: { messages: older, oldest_loaded_seq: 0, has_more_messages: false } });
  const audit = scroller.getByRole("button", { name: /Assistant activity/ });
  await expect(audit).toBeVisible();
  await expect(toggle).toContainText("Reader");
  await expectSavedSelection(answer, selected);
  const finished: Message = { ...card, seq: 260, tool_input: { ...card.tool_input, status: "completed" },
    runtime_metadata: { ...scope, record: { version: 1, source, work,
    observation: { status: "completed", observation_status: "closed", coverage: "partial", truncated: false } } } };
  replaceOnReconnect({ messages: [...older, ...latest, finished], next_message_seq: 261, oldest_loaded_seq: 0, has_more_messages: false });
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await expect(scroller.locator(".subagent-status")).toHaveText("Completed · No confirmed answer yet");
  await expectSavedSelection(answer, selected);
  expect(await node.evaluate(text => text.isConnected && document.getSelection()?.anchorNode === text)).toBe(true);
  await node.dispose();
  await audit.click();
  await scroller.getByRole("button", { name: /invoke_subagent/ }).click();
  await expect(scroller.locator(".tool-detail").filter({ hasText: "TypeName" })).toBeVisible();
  expect(submissions).toBe(0);
});

test("a native command shows its recorded exit separately from assistant results", async ({ page }) => {
  const command: Message = { role: "system", type: "native_subagent", seq: 1,
    tool_input: { card_id: "command", name: "Antigravity native command", status: "failed" },
    runtime_metadata: { request_id: "previous", attempt_id: "older", record: {
      version: 1, source: { kind: "acp", session_id: "root", root_session_id: "root", input_group_id: "input" },
      work: { kind: "command", card_id: "command", trigger_tool_call_id: "launch" },
      observation: { status: "failed", observation_status: "closed", coverage: "partial", truncated: false, exit_code: 7 },
    } } };
  const { scroller } = await openChat(page, { messages: [command], next_message_seq: 2, oldest_loaded_seq: 1, has_more_messages: false });
  await expect(scroller.locator(".subagent-failed .subagent-status")).toHaveText("Exit code 7");
});

for (const width of [1280, 390]) for (const backend of ["codex", "antigravity-cli", "claude-code"] as const) {
  test(`parallel helper cards retain their task names in reverse completion order (${backend}, ${width}px)`, async ({ page }) => {
    await page.setViewportSize({ width, height: 844 });
    const { scroller, send } = await openChat(page, 1, [], { backend });
    let seq = 1;
    const children = ["History", "Selection"].map(label => {
      const description = label + " " + "validation ".repeat(9).trim();
      const tool_call_id = "spawn-" + label;
      const base = { type: "subagent", name: "Reviewer", description, task_id: label };
      if (backend === "claude-code") {
        const runtime_metadata = { ...acpAttempt, tool_call_id };
        send({ type: "tool_use", seq: ++seq, tool: "Task", input: { description }, runtime_metadata });
        return { ...base, tool_call_id, runtime_metadata };
      }
      if (backend === "codex") {
        const spawn = { ...identity("root", tool_call_id), tool_call_id };
        send({ type: "tool_use", seq: ++seq, tool: "spawnAgent", runtime_metadata: spawn, input: {
          threadId: "root", turnId: "turn", item: { type: "collabAgentToolCall", id: tool_call_id, tool: "spawnAgent",
            senderThreadId: "root", receiverThreadIds: [label], agentsStates: {}, status: "inProgress", prompt: description } } });
        return { type: "subagent", task_id: label, name: "Reviewer", tool_call_id,
          runtime_metadata: { ...identity(label, "item"), tool_call_id },
          native_thread_id: label, native_turn_id: "turn", parent_thread_id: "root", card_id: label };
      }
      const runtime_metadata: RuntimeMetadata =
        { ...acpAttempt, record: { version: 1, work: { card_id: label }, source: {
          ...acpRoot, session_id: label, parent_session_id: "parent" } } };
      return { ...base, card_id: label, runtime_metadata };
    });
    for (const child of children) send({ ...child, status: "running", ...(backend !== "claude-code" && { seq: ++seq }) });
    const toggles = scroller.locator(".subagent-summary-row");
    const check = async (status: string) => {
      await expect(toggles).toHaveText(children.map(child => new RegExp(`Reviewer.*${child.task_id}.*${status}`)));
      for (const toggle of await toggles.all()) {
        const layout = await toggle.evaluate(button => ({
          height: button.getBoundingClientRect().height, overflow: button.scrollWidth > button.clientWidth,
          description: button.querySelector(".subagent-description")!.clientWidth,
          arrow: button.querySelector("svg:last-child")!.getBoundingClientRect().width,
        }));
        expect(layout.overflow).toBe(false);
        expect(layout.description).toBeGreaterThan(24);
        expect(layout.arrow).toBeGreaterThan(0);
        if (width === 390) expect(layout.height).toBeGreaterThanOrEqual(44);
        else expect(layout.height).toBeLessThanOrEqual(32);
      }
      expect(await scroller.evaluate(node => node.scrollWidth <= node.clientWidth &&
        document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    };
    await check("Running");
    await toggles.first().press("Enter");
    for (const child of [...children].reverse()) {
      if (backend === "codex") {
        const source = identity(child.task_id, "reply");
        send({ type: "assistant_text", seq: ++seq, content: "Verified",
          runtime_metadata: { ...source, native: { ...source.native!, phase: "final_answer" } } });
      } else if (backend === "antigravity-cli") {
        send({ type: "assistant_text", seq: ++seq, content: "Checking notes", runtime_metadata: child.runtime_metadata,
          tool_input: { acp_session_message: { message_id: "progress", mode: "patch", replace_content: true,
            sender_session_id: child.task_id, recipient_session_id: "parent" } } });
      }
      send({ ...child, status: "completed", ...(backend === "claude-code"
        ? { description: "Finishing verification", summary: "Verified" } : { seq: ++seq }) });
    }
    await check("Completed");
    await expect(toggles.first()).toHaveAttribute("aria-expanded", "true");
    await expect(toggles.last()).toHaveAttribute("aria-expanded", "false");
    if (backend === "antigravity-cli") {
      await expect(toggles).toHaveText([/No confirmed answer yet/, /No confirmed answer yet/]);
      await expect(scroller.getByText("Checking notes")).toHaveCount(1);
      await expect(scroller.getByText("Observed output")).toHaveCount(1);
    } else await expect(scroller.getByText("Verified", { exact: true })).toHaveCount(2);
    await toggles.first().press("Space");
    await expect(toggles.first()).toHaveAttribute("aria-expanded", "false");
  });
}

test("an expanded Claude helper offers a return for its final summary and keeps it on view switch", async ({ page }) => {
  const { scroller, send, session } = await openChat(page, 4);
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "claude-tool" };
  send({ type: "tool_use", seq: 5, tool: "Task", input: { description: "Read" }, runtime_metadata });
  send({ type: "subagent", task_id: "claude-helper", tool_call_id: "claude-tool", runtime_metadata,
    status: "running", name: "Claude helper", description: "Reading", prompt: "Read the notes" });
  await expect(scroller.locator(".subagent-description")).toHaveText("Read");
  await scroller.getByRole("button", { name: /Claude helper Read/ }).click();
  await expect(scroller.getByText("Parent call: started · Child work: running")).toBeVisible();
  const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
  await expect(jump).toHaveCount(0);
  send({ type: "subagent", task_id: "claude-helper", tool_call_id: "claude-tool", runtime_metadata, status: "completed",
    summary: "Claude generated an answer.\n".repeat(55) + "Final Claude line" });
  await expect(scroller.locator(".subagent-summary")).toContainText("Final Claude line");
  await expect(scroller.locator(".subagent-description")).toHaveText("Read");
  await expect(scroller.locator(".subagent-detail").getByText("Answer", { exact: true })).toBeVisible();
  await expect(scroller.locator(".subagent-detail").getByText("brief", { exact: true })).toBeVisible();
  await expect(jump).toBeVisible();
  await page.getByRole("button", { name: /^Schedules/ }).click();
  await expect(scroller).toBeHidden();
  await page.locator(".session-item", { hasText: session.name }).click();
  await expect(scroller).toBeVisible();
  await expect(jump).toBeVisible();
  await jump.click();
  await expect(jump).toHaveCount(0);
});

test("saving a capped helper item preserves its selected prefix and visible passage", async ({ page }) => {
  await mockHelperDetails(page, 5);
  const { scroller, send } = await openChat(page, 4);
  send({ type: "subagent", ...helper, seq: 5 });
  await scroller.getByRole("button", { name: /Helper Reading/ }).click();
  const runtime_metadata = identity("helper", "capped-answer");
  const content = Array.from({ length: 225 }, (_, index) => `Helper block ${index} contains a unique marker and enough words to fill the preview.`).join("\n\n");
  send({ type: "assistant_delta", content, runtime_metadata });
  const answer = scroller.locator(".subagent-detail .subagent-summary");
  await expect(answer).toHaveText(/…$/);
  const selected = await selectLiveWords(answer, /Helper block \d+/);
  send({ type: "assistant_text", seq: 6, runtime_metadata, content });
  await expect(answer).toContainText("Helper block 224");
  await expectSavedSelection(answer, selected);
  await expect(page.getByRole("button", { name: "Jump to latest", exact: true })).toBeVisible();
});

test("collapsing a tool clamps the viewport without restoring following", async ({ page }) => {
  const { scroller, send, output, gap } = await openChat(page);
  send({ type: "tool_result", seq: 41, output: Array.from({ length: 100 }, (_, index) => `Detail line ${index}`).join("\n") });
  const result = scroller.locator(".msg-tool-result");
  const header = result.locator(".tool-header");
  await expect(header).toBeInViewport();
  await expect.poll(gap).toBeLessThanOrEqual(2);
  const height = () => scroller.evaluate((element) => element.scrollHeight);
  const initialHeight = await height();
  await header.click();
  await expect(result.locator(".tool-detail")).toBeVisible();
  await expect.poll(height).toBeGreaterThan(initialHeight);
  const expandedTop = await scroller.evaluate((element) => element.scrollTop);
  await scroller.hover({ position: { x: 5, y: 20 } });
  await page.mouse.wheel(0, 24);
  await expect.poll(() => scroller.evaluate((element) => element.scrollTop)).toBeGreaterThan(expandedTop + 8);
  await expect.poll(gap).toBeGreaterThan(10);
  const expandedHeight = await height();
  await header.click();
  await expect(result.locator(".tool-detail")).toHaveCount(0);
  await expect.poll(height).toBeLessThan(expandedHeight);
  // A delayed list compensation can otherwise become the observed baseline.
  const collapsedTop = Math.min(expandedTop, await scroller.evaluate(element => element.scrollHeight - element.clientHeight));
  await observeScrollPosition(scroller, collapsedTop);
  send({ type: "assistant_delta", content: output("Output after collapse") });
  await expect(scroller.getByTestId("streaming-text")).toContainText("Output after collapse line 12");
  await observeScrollPosition(scroller, collapsedTop);
});

test("a touch tap on bottom text preserves paused reading after collapsing a tool", async ({ page }) => {
  const { scroller, send, output, gap } = await openChat(page, 1);
  send({ type: "tool_result", seq: 2, output: "Short tool details" });
  const result = scroller.locator(".msg-tool-result");
  const header = result.locator(".tool-header");
  await header.click();
  await expect(result.locator(".tool-detail")).toBeVisible();
  await header.click();
  await expect(result.locator(".tool-detail")).toHaveCount(0);
  await expect.poll(gap).toBeLessThanOrEqual(2);
  const touch = await page.context().newCDPSession(page);
  try {
    await touch.send("Emulation.setTouchEmulationEnabled", { enabled: true, maxTouchPoints: 1 });
    const text = await scroller.getByText("Saved row 1", { exact: true }).boundingBox();
    const x = text!.x + text!.width / 2, y = text!.y + text!.height / 2;
    await touch.send("Input.dispatchTouchEvent", { type: "touchStart", touchPoints: [{ x, y, id: 1 }] });
    await touch.send("Input.dispatchTouchEvent", { type: "touchEnd", touchPoints: [] });
    const before = await scroller.evaluate((element) => element.scrollTop);
    send({ type: "assistant_delta", content: output("Output after a non-navigating tap").repeat(4) });
    await expect(scroller.getByTestId("streaming-text")).toContainText("Output after a non-navigating tap line 12");
    await observeScrollPosition(scroller, before);
  } finally { await touch.detach(); }
});

test("loading an outside-window question pauses following through new output", async ({ page }) => {
  const question: PendingQuestion = { question_id: "outside", request_id: "request", attempt_id: "attempt",
    body_state: "preview", message_seq: 0, detail_ref: "/api/sessions/follow-output/messages/0", questions: [] };
  const { scroller, send, output } = await openChat(page, 40, [question]);
  let release!: () => void;
  const body = new Promise<void>((resolve) => { release = resolve; });
  await mockChatGet(page, "/api/sessions/follow-output/messages/0?view=browser", async (route) => {
    await body;
    await route.fulfill({ json: { role: "assistant", type: "question_request", seq: 0, tool_use_id: "outside",
      tool_input: { question_id: "outside", request_id: "request", attempt_id: "attempt",
        questions: [{ question: "Read the complete question", options: [{ label: "Continue" }] }] } } });
  });
  try {
    const outside = page.getByLabel("Questions outside the history window");
    await outside.getByRole("button", { name: "Load full question" }).click();
    await expect(outside.getByRole("status")).toHaveText("Loading full question…");
    const before = await scroller.evaluate((element) => element.scrollTop);
    send({ type: "assistant_delta", content: output("While loading outside question") });
    await expect(scroller.getByTestId("streaming-text")).toContainText("While loading outside question line 12");
    await observeScrollPosition(scroller, before);
    release();
    await expect(outside).toContainText("Read the complete question");
  } finally { release(); }
});

test("resizing the current viewport retains bottom following without new output", async ({ page }) => {
  const { gap } = await openChat(page);
  const viewport = page.viewportSize()!;
  await page.setViewportSize({ ...viewport, height: viewport.height - 180 });
  await expect.poll(gap).toBeLessThanOrEqual(2);
});
