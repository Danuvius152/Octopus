import { readFile, writeFile } from "node:fs/promises";
import { capturePaint, type PaintFrame } from "./paint-capture";
import { isEmptyChatCollection, mockChatHttp, mockChatSocket, mockChatTest as test } from "./mock-chat";
import { backendCatalogFixture } from "../src/test-support/backendCatalog";
import { expect, type WebSocketRoute } from "./test";
import type { Locator, Page, Route } from "@playwright/test";
import { enterAccountCredentials } from "./current-account";
import type { Message } from "../src/stores/sessionStore";
import type { RuntimeMetadata } from "../src/api";

test.use({ launchOptions: { ignoreDefaultArgs: ["--hide-scrollbars"] } });

async function verifyPaint(page: Page, target: Locator, action: () => Promise<void | { stableAt: number; endAt: number }>) {
  const marker = await target.evaluate(element => {
    const range = document.createRange();
    range.selectNodeContents(element);
    const { x, y, width, height } = range.getBoundingClientRect();
    return { x, y, width, height };
  });
  const info = test.info();
  const paints: PaintFrame[] = [];
  let stableWindow: { stableAt: number; endAt: number } | undefined;
  const timeline = await target.evaluateHandle(element => {
    // CDP omits identical frames. Animate a corner outside the reading
    // region to keep compositor timestamps available during a long layout.
    const clock = document.createElement("div");
    clock.style.cssText = "position:fixed;top:0;right:0;width:4px;height:4px;background:black;pointer-events:none;z-index:2147483647";
    document.body.append(clock);
    clock.animate([{ opacity: 0.1 }, { opacity: 1 }], { duration: 400, iterations: Infinity, direction: "alternate" });
    const original = element.closest("[data-index]")!;
    const index = original.getAttribute("data-index");
    const now = () => performance.timeOrigin + performance.now();
    let changed = 0;
    const button = element.closest(".chat-messages")!.querySelector('.btn-load-older[aria-disabled="true"]');
    const observer = new MutationObserver(records => {
      if (records.some(record => record.target === button && record.attributeName === "aria-disabled") ||
          !original.isConnected || original.getAttribute("data-index") !== index) {
        changed = now();
        observer.disconnect();
      }
    });
    observer.observe(element.closest(".chat-messages")!, { subtree: true, childList: true, attributes: true, attributeFilter: ["data-index", "aria-disabled"] });
    const start = performance.now();
    return () => {
      observer.disconnect();
      clock.remove();
      const longFrames = performance.getEntriesByType("long-animation-frame").filter(entry => entry.startTime >= start)
        .map(entry => entry.toJSON());
      return { timeOrigin: performance.timeOrigin, changed, end: now(), longFrames };
    };
  });
  await capturePaint(page, info, async frames => {
    await expect.poll(() => frames.length).toBeGreaterThan(0);
    const before = frames.length;
    const settled = await action();
    if (settled) {
      stableWindow = settled;
      // CDP can omit refreshes. Require actual compositor samples, including
      // one after the last DOM frame, before detaching the screencast.
      await expect.poll(() => frames.at(-1)?.timestamp ?? 0).toBeGreaterThanOrEqual(settled.endAt);
      await expect.poll(() => frames.filter(frame => frame.timestamp >= settled.stableAt).length).toBeGreaterThanOrEqual(30);
    }
    expect(frames.length).toBeGreaterThan(before);
    paints.push(...frames);
  });
  const timing = await timeline.evaluate(stop => stop());
  await timeline.dispose();
  const shifts = [];
  const unshifted = [];
  const ink: number[] = [];
  const similarity = [];
  let baseline: number[] | undefined;
  for (const paint of paints) {
    const jpeg = await readFile(info.outputPath(paint.file), "base64");
    const mask = await page.evaluate(async ({ jpeg, marker }) => {
      const image = new Image();
      image.src = "data:image/jpeg;base64," + jpeg;
      await image.decode();
      const canvas = document.createElement("canvas");
      canvas.width = innerWidth;
      canvas.height = innerHeight;
      const ctx = canvas.getContext("2d")!;
      ctx.drawImage(image, 0, 0, innerWidth, innerHeight);
      const pixels = ctx.getImageData(marker.x, marker.y, marker.width, marker.height).data;
      const dark = [];
      for (let i = 0; i < pixels.length; i += 4) dark.push(Number(pixels[i] < 150));
      return dark;
    }, { jpeg, marker });
    baseline ??= mask;
    const count = mask.reduce((sum, pixel) => sum + pixel, 0);
    ink.push(count);
    // A one-pixel vertical shift can halve raw glyph overlap. Match only
    // within the same two CSS pixels allowed by the independent DOM trace.
    const scores = [0, -1, 1, -2, 2].map(shift => {
      const delta = shift * Math.trunc(marker.width);
      const common = mask.reduce((sum, pixel, i) => sum + pixel * (baseline![i - delta] ?? 0), 0);
      return { shift, score: 2 * common / (ink[0] + count) };
    });
    unshifted.push(scores[0].score);
    const best = scores.reduce((a, b) => a.score >= b.score ? a : b);
    shifts.push(best.shift);
    similarity.push(best.score);
  }
  const evidence = { paints, marker, ink, similarity, shifts, unshifted, timing, stableWindow };
  await writeFile(info.outputPath("paint.json"), JSON.stringify(evidence));
  expect(paints[0].timestamp).toBeLessThan(timing.changed);
  expect(paints.at(-1)!.timestamp).toBeGreaterThanOrEqual(timing.changed);
  expect(Math.min(...ink), "text remains painted on every compositor frame").toBeGreaterThan(20);
  expect(Math.min(...similarity), "glyphs match the pre-merge passage").toBeGreaterThan(0.8);
}

async function dragHistory(page: Page, scroller: Locator, kind: "touch" | "inertia",
  arrive: () => Promise<void>, frames: (count: number) => Promise<void>) {
  const cdp = await page.context().newCDPSession(page);
  try {
    await cdp.send("Emulation.setTouchEmulationEnabled", { enabled: true });
    const box = (await scroller.boundingBox())!;
    const x = box.x + box.width / 2, y = box.y + 80;
    // Chromium computes fling velocity from input time. Keep the same
    // 20 ms cadence in both trials even if CDP delivery misses a frame.
    const path = [0, 30, 60, 90, 130, 180, 235];
    const start = Date.now() - (path.length - 1) * 20 - 2;
    const timestamp = (ms: number) => kind === "inertia" ? (start + ms) / 1000 : undefined;
    for (const [index, delta] of path.entries()) {
      await cdp.send("Input.dispatchTouchEvent", { type: delta ? "touchMove" : "touchStart",
        timestamp: timestamp(index * 20), touchPoints: [{ x, y: y + delta, id: 1 }] });
      if (kind === "touch" && delta === 60) await arrive();
      // Lift at the end of the flick, without a stationary frame that can
      // cancel Chromium's fling when the runner is under load.
      if (kind !== "inertia" || delta !== 235) await frames(1);
    }
    if (kind === "touch") await frames(10);
    await cdp.send("Input.dispatchTouchEvent", { type: "touchEnd", timestamp: timestamp((path.length - 1) * 20 + 2), touchPoints: [] });
    if (kind === "inertia") {
      await arrive();
      // Keep the emulated input device attached through the fling in
      // both trials, including the control with no network work here.
      await frames(30);
    }
  } finally {
    await cdp.detach();
  }
}

async function motionTrial(page: Page, scroller: Locator, kind: string, release: () => Promise<void>, delayed: boolean) {
  const frames = (n: number) => page.evaluate(async count => {
    for (let i = 0; i < count; i++) await new Promise<number>(requestAnimationFrame);
  }, n);
  await scroller.evaluate(node => { node.scrollTop = 330; });
  await frames(8);
  const trace = await scroller.evaluateHandle(node => {
    const offsets: number[] = [];
    const focus = document.activeElement;
    let focused = true;
    const events: { kind: string; at: number; top: number }[] = [];
    const controller = new AbortController();
    for (const kind of ["wheel", "scroll", "scrollend", "touchend", "pointerup", "keydown"]) {
      node.addEventListener(kind, () => events.push({ kind, at: performance.now(), top: node.scrollTop }),
        { signal: controller.signal, passive: true });
    }
    let frame = 0;
    const sample = () => {
      const row = node.querySelector('[data-message-key="message:200"]');
      if (!row) throw new Error("Original reading row left the virtual range");
      focused &&= focus === document.activeElement;
      offsets.push(row.getBoundingClientRect().top - node.getBoundingClientRect().top);
      frame = requestAnimationFrame(sample);
    };
    sample();
    return () => { cancelAnimationFrame(frame); controller.abort(); return { offsets, events, focused: focused && focus === document.activeElement }; };
  });
  const arrive = async () => { if (!delayed) await release(); };
  if (kind === "thumb") {
    const { x, y, gutter } = await scroller.evaluate(node => {
      if (!(node instanceof HTMLElement)) throw new Error("Missing HTML scrollport");
      const box = node.getBoundingClientRect();
      const gutter = node.offsetWidth - node.clientWidth;
      return { gutter, x: box.right - gutter / 2,
        y: box.top + node.clientHeight * (node.scrollTop + node.clientHeight / 2) / node.scrollHeight };
    });
    expect(gutter).toBeGreaterThan(0);
    await page.mouse.move(x, y);
    await page.mouse.down();
    await page.mouse.move(x, y - 12, { steps: 3 });
    await arrive();
    await frames(6);
    // Wait for each native displacement so pointerup cannot discard the
    // last coalesced move in just one of the two trials.
    for (let step = 1; step <= 5; step++) {
      const before = await scroller.evaluate(node => node.scrollTop);
      await page.mouse.move(x, y - 12 - step * 18 / 5);
      await expect.poll(() => scroller.evaluate(node => node.scrollTop), { intervals: [16] }).toBeLessThan(before);
    }
    await page.mouse.up();
  } else if (kind === "touch" || kind === "inertia") {
    await dragHistory(page, scroller, kind, arrive, frames);
  } else if (kind === "keys") {
    for (let i = 0; i < 5; i++) {
      await page.keyboard.down("ArrowUp");
      if (i === 0) {
        await arrive();
        // Allow the first native key scroll to finish before auto-repeat.
        await frames(30);
        expect(await scroller.evaluate(node => node.scrollTop)).toBeLessThan(330);
      }
      await frames(2);
    }
    await page.keyboard.up("ArrowUp");
  } else {
    await scroller.hover();
    const steps = kind === "wheel" ? [80, 80, 80] : [16, 28, 40, 44, 38, 30, 22, 14, 8];
    for (const [index, distance] of steps.entries()) {
      await page.mouse.wheel(0, -distance);
      if (!index) await arrive();
      await frames(1);
    }
  }
  if (kind !== "inertia") await frames(30);
  if (delayed) await release();
  await expect(scroller.getByText("Loading earlier messages…")).toHaveCount(0);
  await frames(30);
  const result = await trace.evaluate(stop => stop());
  await trace.dispose();
  return result;
}

function holdAnimationFrames() {
  const request = window.requestAnimationFrame, cancel = window.cancelAnimationFrame;
  let serial = 0;
  const pending = new Map<number, FrameRequestCallback>();
  window.requestAnimationFrame = (callback) => { const id = --serial; pending.set(id, callback); return id; };
  window.cancelAnimationFrame = (id) => { if (id < 0) pending.delete(id); else cancel(id); };
  return {
    flush: () => { for (const id of [...pending.keys()]) { const callback = pending.get(id); pending.delete(id); callback?.(performance.now()); } },
    release: () => { window.requestAnimationFrame = request; window.cancelAnimationFrame = cancel;
      for (const callback of pending.values()) request(callback); pending.clear(); },
  };
}

for (const withSpawn of [false, true]) {
test(withSpawn ? "App Server card retains the button and selection as parent audit enters the history window" :
  "native cards retain content, order and saved references across a long history boundary", async ({ page }) => {
  const session = { id: "long-native-history", agent_id: "history-agent", name: "Native history",
    backend: "codex", status: "idle", archived: false, working_dir: "/tmp", created_at: "2026-11-02T00:00:00Z" };
  const run = (thread: string, name: string, status: "completed" | "running" = "completed") => ({
    task_id: thread, card_id: `card-${thread}`, native_thread_id: thread, native_turn_id: "turn",
    name, status, description: "", prompt: "", summary: "", steps: [], runtime_metadata: {
      request_id: "request", attempt_id: "attempt", native: { thread_id: thread, turn_id: "turn",
        root_thread_id: "root", root_turn_id: "turn" },
    },
  });
  const observed = run("reader", "Saved reader");
  const reader = withSpawn ? { ...observed, tool_call_id: "reader-spawn", parent_thread_id: "root",
    runtime_metadata: { ...observed.runtime_metadata, tool_call_id: "reader-spawn",
      native: { ...observed.runtime_metadata.native, parent_thread_id: "root" } } } : observed;
  const sibling = run("sibling", "Saved sibling");
  const detached = run("uncaptured", "Snapshot only", "running");
  const readerOutput = { ...reader.runtime_metadata, tool_call_id: null,
    native: { ...reader.runtime_metadata.native, item_id: "recent", phase: "final_answer" } };
  const row = (seq: number, content = `History row ${seq}`): Message => ({ role: "assistant", type: "text", seq, content });
  const status = ({ runtime_metadata, ...tool_input }: ReturnType<typeof run>, seq: number): Message => ({
    role: "system", type: "native_subagent", seq, runtime_metadata, tool_input,
  });
  const messages = Array.from({ length: 200 }, (_, index) => row(200 + index));
  messages[0] = { ...row(200, "Recent reader body"), runtime_metadata: readerOutput };
  messages[2] = status(sibling, 202);
  messages[3] = { ...row(203, "Sibling body"), runtime_metadata: { ...sibling.runtime_metadata,
    native: { ...sibling.runtime_metadata.native, item_id: "sibling", phase: "final_answer" } } };
  const earlier = Array.from({ length: 200 }, (_, index) => row(index));
  if (withSpawn) {
    const runtime_metadata = { ...reader.runtime_metadata,
      native: { thread_id: "root", turn_id: "turn", root_thread_id: "root", root_turn_id: "turn", item_id: "spawn" } };
    earlier[195] = { role: "assistant", type: "tool_use", seq: 195, tool_name: "spawnAgent", runtime_metadata };
    earlier[196] = { role: "tool", type: "tool_result", seq: 196, tool_name: "spawnAgent",
      content: "Reader spawn returned", runtime_metadata };
    const pending = status(reader, 197);
    earlier[197] = { ...pending, runtime_metadata,
      tool_input: { ...pending.tool_input, native_turn_id: null, status: "running" } };
  }
  earlier[198] = status(reader, 198);
  earlier[199] = { ...row(199, "Earlier reader body"), runtime_metadata: { ...readerOutput,
    native: { ...readerOutput.native, item_id: "earlier" } } };
  const pages: Route[] = [];
  const detailReads: number[] = [];
  const prefix = `/api/sessions/${session.id}`;
  await mockChatHttp(page, (url) => url.pathname.startsWith("/api/"), async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const method = route.request().method();
    let data: unknown;
    if (method === "POST" && path === "/api/auth/login") data = { token: "history-token" };
    else if (method !== "GET") return route.fallback();
    else if (path === "/api/auth/state") data = { accounts_exist: true };
    else if (path === "/api/auth/identity") data = { user_id: "history-user", label: "Reader", is_admin: false };
    else if (path === "/api/agents") data = [{ id: session.agent_id, name: "Octo", backend: "codex", pinned: true, is_system: true }];
    else if (path === "/api/backends") data = backendCatalogFixture(["codex"], "codex");
    else if (path === "/api/sessions") data = [session];
    else if (path === `${prefix}/messages`) {
      expect(url.searchParams.get("before_seq")).toBe("200");
      pages.push(route);
      return;
    } else if (path.startsWith(`${prefix}/native-details/`)) {
      const anchor_seq = Number(path.split("/").at(-1));
      detailReads.push(anchor_seq);
      data = { anchor_seq, child: reader, availability: "available",
        messages: anchor_seq === 198 ? [earlier[199], messages[0]] : [messages[0]],
        next_after_seq: 200, has_more: false };
    } else if (path === prefix) data = { ...session, messages, next_message_seq: 400, oldest_loaded_seq: 200,
      has_more_messages: true, pending_questions: [], subagents: [detached],
      dispatch_state: { generation: "native-history-service", revision: 1, paused: false,
        active_request_id: null, active_operation: null, items: [] } };
    else if (path === `/api/sessions/${session.id}/submissions`) data = { items: [], next_cursor: null };
    else if (isEmptyChatCollection(path, [session.id])) data = [];
    return data === undefined ? route.fallback() : route.fulfill({ json: data });
  });
  await mockChatSocket(page, "history-token", () => {});
  await page.goto("/");
  await enterAccountCredentials(page, { username: "reader", password: "mock-password" });
  await page.locator(".agent-item", { hasText: "Octo" }).click();
  await page.locator(".session-item", { hasText: session.name }).click();
  const scroller = page.locator(".chat-messages");
  const snapshot = scroller.locator(".subagent-card", { hasText: detached.name });
  await snapshot.getByRole("button").click();
  await expect(snapshot.getByText(/No saved reference/)).toBeVisible();
  expect(detailReads).toEqual([]);

  await scroller.press("Home");
  await expect.poll(() => pages.length).toBe(1);
  const names = scroller.locator(".subagent-name");
  const summaries = scroller.locator(".subagent-summary");
  await expect(names).toHaveText(["Sub-agent", sibling.name]);
  await expect(summaries).toHaveText(["Recent reader body", "Sibling body"]);
  const observedCard = scroller.getByRole("button", { name: /Sub-agent.*Unconfirmed/ });
  await observedCard.click();
  expect(detailReads).toEqual([]);
  await scroller.getByText("View saved log").click();
  const original = withSpawn ? await observedCard.elementHandle() : undefined;
  const history = scroller.getByRole("region", { name: "Saved helper details" });
  const loadedDetail = history.getByText("Recent reader body");
  await expect(loadedDetail).toBeVisible();
  expect(detailReads).toEqual([200]);
  let detailNode;
  if (withSpawn) {
    detailNode = await loadedDetail.elementHandle();
    await loadedDetail.evaluate((body) => {
      const text = body.firstChild;
      if (!text) throw new Error("Saved detail was not mounted");
      document.getSelection()!.setBaseAndExtent(text, 0, text, 6);
    });
  } else {
    await observedCard.click();
  }

  await pages[0].fulfill({ json: { messages: earlier, oldest_loaded_seq: 0, has_more_messages: false } });
  await expect(scroller.getByText("Loading earlier messages…")).toHaveCount(0);
  await expect(names).toHaveText([reader.name, sibling.name]);
  await expect(summaries).toHaveText(withSpawn ? ["Sibling body"] : ["Earlier reader body Recent reader body", "Sibling body"]);
  const savedCard = scroller.getByRole("button", { name: /Saved reader/ });
  if (original) {
    expect(await savedCard.evaluate((button, previous) => button === previous, original)).toBe(true);
    await expect(savedCard).toHaveAttribute("aria-expanded", "true");
    expect(await page.evaluate(() => document.getSelection()?.toString())).toBe("Recent");
    expect(await loadedDetail.evaluate((body, previous) => body === previous, detailNode)).toBe(true);
    await expect(scroller.getByRole("button", { name: "spawnAgent" })).toBeVisible();
    await expect(scroller.getByRole("button", { name: /Result.*Reader spawn returned/ })).toBeVisible();
    expect(detailReads).toEqual([200]);
  } else {
    await savedCard.click();
    await scroller.getByText("View saved log").click();
    await expect(loadedDetail).toBeVisible();
    await expect(history.getByText("Earlier reader body")).toHaveCount(0);
    expect(detailReads).toEqual([200]);
    await history.getByRole("button", { name: "Refresh details" }).click();
    await expect(history.getByText("Earlier reader body")).toBeVisible();
    expect(detailReads).toEqual([200, 198]);
  }
  expect(pages).toHaveLength(1);
});
}

for (const delegated of [false, true]) {
test.describe(delegated ? "delegation history" : "ordinary history", () => {
for (const scenario of ["prefetch-short-wide", "prefetch-short-narrow", "prefetch-long-wide", "prefetch-long-narrow",
  "prefetch-inertia-wide", "prefetch-inertia-narrow", "prefetch-hidden-wide", "prefetch-hidden-narrow", "mixed", "child-only", "interrupted", "deep-mixed", "deep-child-only", "live-footer", "jump-latest",
  "pending-font", "cross-forward", "cross-backward", "cross-boundary-forward", "cross-boundary-backward",
  "cross-unmounted-forward", "cross-unmounted-backward",
  "deep-font-takeover", "empty-focused", "empty-moved", "empty-boundary",
  "motion-wheel-wide", "motion-trackpad-wide", "motion-thumb-wide", "motion-keys-wide", "motion-touch-wide", "motion-inertia-wide",
  "motion-wheel-narrow", "motion-trackpad-narrow", "motion-thumb-narrow", "motion-keys-narrow", "motion-touch-narrow", "motion-inertia-narrow",
  "deep-font-wide", "deep-font-narrow", "deep-font-image-wide", "deep-selection-wide", "deep-selection-narrow",
  "frames-wide-15", "frames-wide-200", "frames-narrow-15", "frames-narrow-200"] as const) {
const prefetch = scenario.startsWith("prefetch-");
const childOnly = scenario === "child-only" || scenario === "deep-child-only";
const deep = scenario.startsWith("deep-");
const selected = scenario.startsWith("deep-selection");
const lateFont = scenario.startsWith("deep-font");
const takeover = scenario === "deep-font-takeover";
if (delegated && !prefetch && !lateFont && !selected && !scenario.startsWith("frames-") && !scenario.startsWith("motion-")) continue;
test(scenario === "interrupted" ? "navigation after history merge retires queued positioning" :
  scenario === "live-footer" ? "history prepend keeps the live paragraph reached while waiting for the older page" :
  scenario === "jump-latest" ? "jump to latest keeps following when a pending older page arrives" :
  `history prepend keeps the visible ${deep ? "paragraph" : "row"} and offset across ${scenario} regrouping and live tail appends`, async ({ page }) => {
  const session = { id: "history-window", origin: delegated ? "delegation" : "user", agent_id: "history-agent", name: "Reading history", backend: "codex",
    status: "idle", archived: false, working_dir: "/tmp", created_at: "2026-11-02T00:00:00Z" };
  const identity = (thread: string): RuntimeMetadata => ({ request_id: "request", attempt_id: "attempt", native: {
    thread_id: thread, turn_id: "turn", item_id: "item", root_thread_id: "root", root_turn_id: "turn",
  } });
  const row = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `History row ${seq}` });
  const messages = prefetch ? Array.from({ length: 200 }, (_, index) => row(349 + index)) : Array.from({ length: 61 }, (_, index) => row(index + 200));
  if (scenario === "pending-font") messages.splice(0, 56);
  const illustrated = scenario === "deep-font-image-wide";
  if (illustrated) await page.route("**/history-diagram.svg", route => route.fulfill({
    contentType: "image/svg+xml", body: '<svg xmlns="http://www.w3.org/2000/svg" width="900" height="320"><rect width="900" height="320" fill="teal"/></svg>',
  }));
  if (deep) messages[3] = { ...row(203), content: Array.from({ length: 60 }, (_, index) =>
    illustrated && index === 49 ? "### Paragraph 50\n\n![diagram](/history-diagram.svg)\n\n" :
    `### Paragraph ${index + 1}\n\nA saved explanation remains readable while new output arrives. ` +
    "这是一段需要连续阅读的历史正文，旧页合并后仍应保持同一段落。\n\n").join("") };
  if (!prefetch && scenario !== "pending-font") messages[1] = { ...row(201), runtime_metadata: identity("helper"), content: "Saved child body" };
  const helper = { card_id: "helper-card", task_id: "helper", native_thread_id: "helper", native_turn_id: "turn",
    runtime_metadata: identity("helper"), status: "running", name: "Helper", description: "Reading", prompt: "", summary: "", steps: [] };
  const pages: Route[] = [];
  let socket!: WebSocketRoute;
  await mockChatHttp(page, (url) => url.pathname.startsWith("/api/"), async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const method = route.request().method();
    let data: unknown;
    if (method === "POST" && path === "/api/auth/login") data = { token: "history-token" };
    else if (method !== "GET") return route.fallback();
    else if (path === "/api/auth/state") data = { accounts_exist: true };
    else if (path === "/api/auth/identity") data = { user_id: "history-user", label: "Reader", is_admin: false };
    else if (path === "/api/agents") data = [{ id: session.agent_id, name: "Octo", backend: "codex", pinned: true, is_system: true }];
    else if (path === "/api/backends") data = backendCatalogFixture(["codex"], "codex");
    else if (path === "/api/sessions") data = [session];
    else if (path === `/api/sessions/${session.id}/messages`) {
      pages.push(route);
      if (!prefetch) expect(url.searchParams.get("before_seq")).toBe(scenario === "pending-font" ? "256" : "200");
      return;
    } else if (path === `/api/sessions/${session.id}`) data = { ...session,
      messages, next_message_seq: prefetch ? 549 : 261, oldest_loaded_seq: prefetch ? 349 : scenario === "pending-font" ? 256 : 200, has_more_messages: true, pending_questions: [], subagents: [helper],
      dispatch_state: { generation: "history-service", revision: 1, paused: false, active_request_id: null, active_operation: null, items: [] },
    };
    else if (path === `/api/sessions/${session.id}/submissions`) data = { items: [], next_cursor: null };
    else if (isEmptyChatCollection(path, [session.id])) data = [];
    return data === undefined ? route.fallback() : route.fulfill({ json: data });
  });
  await mockChatSocket(page, "history-token", (ws) => { socket = ws; });
  if (scenario === "jump-latest") await page.emulateMedia({ reducedMotion: "reduce" });
  const scroller = page.locator(".chat-messages");
  const openHistory = async () => {
    await page.goto("/");
    await enterAccountCredentials(page, { username: "reader", password: "mock-password" });
    await page.locator(".agent-item", { hasText: "Octo" }).click();
    if (delegated) await page.getByTitle("Show delegation sessions").click();
    await page.locator(".session-item", { hasText: session.name }).click();
    await expect(scroller.getByText(prefetch ? "History row 548" : "History row 260", { exact: true })).toBeVisible();
    if (prefetch || scenario.startsWith("frames-") || selected || lateFont || scenario.startsWith("motion-")) {
      const narrow = scenario.includes("narrow");
      await page.setViewportSize({ width: narrow ? 390 : 1366, height: 850 });
      await page.evaluate(() => document.fonts.ready);
    }
  };
  await openHistory();
  if (prefetch) {
    const frames = (count: number) => page.evaluate(async n => {
      for (let i = 0; i < n; i++) await new Promise<number>(requestAnimationFrame);
    }, count);
    const cursors = () => pages.map(route => Number(new URL(route.request().url()).searchParams.get("before_seq")));
    const geometry = () => scroller.evaluate(node => {
      const first = node.querySelector<HTMLElement>("[data-message-key]");
      return { first: first?.dataset.messageKey, top: node.scrollTop, height: node.clientHeight,
        above: first && Math.max(0, node.getBoundingClientRect().top - first.getBoundingClientRect().top) };
    });
    await scroller.press("PageUp");
    await frames(25);
    const inertia = scenario.includes("inertia");
    const initialTop = inertia ? 620 : 520;
    await scroller.evaluate((node, top) => { node.scrollTop = top; }, initialTop);
    await frames(8);
    expect((await geometry()).top).toBe(initialTop);
    expect(cursors()).toEqual([]);
    const waits = await scroller.evaluateHandle(node => {
      let reached: number | undefined;
      const scroll = () => { if (node.scrollTop <= 0) reached ??= performance.now(); };
      node.addEventListener("scroll", scroll);
      return () => {
        node.removeEventListener("scroll", scroll);
        return reached === undefined ? 0 : performance.now() - reached;
      };
    });
    let releaseTop: number | undefined;
    if (inertia) {
      const release = await scroller.evaluateHandle(node => {
        let top = -1;
        node.addEventListener("touchend", () => { top = node.scrollTop; }, { once: true });
        return () => top;
      });
      await dragHistory(page, scroller, "inertia", async () => {}, frames);
      releaseTop = await release.evaluate(read => read());
      expect(releaseTop).toBeGreaterThan((await geometry()).height / 2 + 48);
    } else {
      const box = (await scroller.boundingBox())!;
      await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
      await page.mouse.wheel(0, -370);
    }
    await expect.poll(cursors).toEqual([349]);
    const trigger = await geometry();
    if (inertia) expect(trigger.top).toBe(0);
    else expect(trigger.top).toBeGreaterThan(0);
    const marker = scroller.getByText("History row 354", { exact: true });
    await expect(marker).toBeInViewport();
    const trace = await scroller.evaluateHandle(node => {
      const samples: { at: number; offset: number | null; mounted: number; top: number }[] = [];
      let frame = 0;
      const tick = () => {
        const row = node.querySelector('[data-message-key="message:354"]');
        const rect = row?.getBoundingClientRect();
        const port = node.getBoundingClientRect();
        samples.push({ at: performance.now(), top: node.scrollTop, mounted: node.querySelectorAll("[data-message-key]").length,
          offset: rect && rect.bottom > port.top && rect.top < port.bottom && row?.textContent?.includes("History row 354")
            ? rect.top - port.top : null });
        frame = requestAnimationFrame(tick);
      };
      tick();
      return () => { cancelAnimationFrame(frame); return samples; };
    });
    const long = scenario.includes("long");
    const hidden = scenario.includes("hidden");
    const bytes: number[] = [];
    const settled: Awaited<ReturnType<typeof geometry>>[] = [];
    const cursor = () => page.evaluate(async sid => {
      const path = "/src/stores/sessionStore.ts";
      const { useSessionStore }: typeof import("../src/stores/sessionStore") = await import(path);
      return useSessionStore.getState().oldestSeq[sid];
    }, session.id);
    const accepted: (number | null | undefined)[] = [];
    let topWait = 0;
    await verifyPaint(page, marker, async () => {
      for (const start of long ? [149] : [149, 1]) {
        const index = bytes.length;
        await expect.poll(() => pages.length).toBe(index + 1);
        if (index) {
          expect(cursors()).toEqual([349, 149]);
          settled.push(await geometry());
        }
        // Release after the original wheel burst has ended.
        await page.waitForTimeout(250);
        const messages = Array.from({ length: (index ? 149 : 349) - start }, (_, i): Message => {
          const seq = start + i;
          if (hidden) return { role: "assistant", type: "thinking", body_state: "inline", seq };
          if (long || index) return row(seq);
          return { role: "assistant", type: "tool_use", tool_name: "subagent:wait", seq,
            runtime_metadata: { request_id: "group", attempt_id: "one", tool_call_id: String(seq) } };
        });
        const body = JSON.stringify({ messages, oldest_loaded_seq: start, has_more_messages: true });
        bytes.push(Buffer.byteLength(body));
        await pages[index].fulfill({ contentType: "application/json", body });
        await expect.poll(cursor).toBe(start);
        accepted.push(await cursor());
        if (!index) topWait = await waits.evaluate(stop => stop());
      }
      await expect(scroller.getByText("Loading earlier messages…")).toHaveCount(0);
      return scroller.evaluate(async node => {
        let stableAt = 0;
        let stable = 0;
        let last = "";
        while (stable < 30) {
          await new Promise<number>(requestAnimationFrame);
          const sample = [node.scrollHeight, node.scrollTop, node.clientHeight, node.querySelectorAll("[data-message-key]").length].join("/");
          stable = sample === last ? stable + 1 : 0;
          if (!stable) stableAt = performance.timeOrigin + performance.now();
          last = sample;
        }
        return { stableAt, endAt: performance.timeOrigin + performance.now() };
      });
    });
    settled.push(await geometry());
    const samples = await trace.evaluate(stop => stop());
    await writeFile(test.info().outputPath("prefetch.json"), JSON.stringify({ trigger, releaseTop, topWait, accepted, settled, samples, bytes, cursors: cursors() }));
    expect(cursors()).toEqual(long ? [349] : [349, 149]);
    expect(samples.map(sample => sample.offset)).not.toContain(null);
    expect(Math.max(...samples.map(sample => Math.abs(sample.offset! - samples[0].offset!)))).toBeLessThanOrEqual(2);
    expect(samples.at(-1)!.mounted).toBeLessThan(60);
    return;
  }
  if (deep) await page.evaluate(() => document.fonts.ready);
  if (scenario === "pending-font") {
    const jump = page.getByRole("button", { name: "Jump to latest" });
    await scroller.getByRole("button", { name: "Load earlier messages" }).click();
    await expect.poll(() => pages.length).toBe(1);
    let release!: () => void;
    const gate = new Promise<void>(resolve => { release = resolve; });
    await page.route("**/unrelated.woff2", async route => {
      await gate;
      await route.abort();
    });
    try {
      await page.evaluate(() => {
        const font = new FontFace("Unrelated", "url(/unrelated.woff2)");
        document.fonts.add(font);
        void font.load().catch(() => {});
      });
      await expect.poll(() => page.evaluate(() => document.fonts.status)).toBe("loading");
      await scroller.getByText("History row 258", { exact: true }).evaluate(element => {
        const text = document.createTreeWalker(element, NodeFilter.SHOW_TEXT).nextNode()!;
        document.getSelection()!.setBaseAndExtent(text, 0, text, 7);
      });
      await pages[0].fulfill({ json: { messages: [row(255)], oldest_loaded_seq: 255, has_more_messages: false } });
      await expect(scroller.getByText("History row 255", { exact: true })).toBeVisible();
      await expect(jump).toHaveCount(0);
      socket.send(JSON.stringify({ type: "status", session_id: session.id, status: "running" }));
      socket.send(JSON.stringify({ type: "assistant_delta", session_id: session.id, content: "Offscreen reply.\n\n".repeat(150) }));
      await expect(jump).toBeVisible();
      expect(await page.evaluate(() => document.fonts.status)).toBe("loading");
      expect(await page.evaluate(() => document.getSelection()?.toString())).toBe("History");
    } finally { release(); }
    return;
  }
  // Reach history through native navigation, which carries reading intent;
  // layout-driven position changes deliberately do not retire following.
  await scroller.press("Home");
  await expect.poll(() => pages.length).toBe(1);
  if (scenario.startsWith("cross-")) {
    await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
    const start = scroller.getByText("History row 202", { exact: true });
    const boundary = scenario.includes("boundary");
    const unmounted = scenario.includes("unmounted");
    const end = scroller.getByText(boundary ? "History row 204" : "History row 203", { exact: true });
    await expect(end).toBeInViewport();
    const initial = await start.elementHandle();
    const backward = scenario.endsWith("backward");
    const read = () => page.evaluate(() => {
      const selection = document.getSelection()!;
      return { text: selection.toString(), anchor: selection.anchorNode?.textContent, offset: selection.anchorOffset,
        focus: selection.focusNode?.textContent, focusOffset: selection.focusOffset };
    });
    await start.evaluate((node, { last, backward, boundary }) => {
      const a = document.createTreeWalker(node, NodeFilter.SHOW_TEXT).nextNode()!;
      const b = document.createTreeWalker(last, NodeFilter.SHOW_TEXT).nextNode()!;
      const from = boundary ? a.textContent!.length : 4;
      const to = boundary ? 0 : 10;
      if (backward) document.getSelection()!.setBaseAndExtent(b, to, a, from);
      else document.getSelection()!.setBaseAndExtent(a, from, b, to);
    }, { last: (await end.elementHandle())!, backward, boundary });
    const before = await read();
    expect(before.text).toContain(boundary ? "row 203" : "row 202");
    await page.keyboard.press("Control+c");
    const copied = await page.evaluate(() => navigator.clipboard.readText());
    await page.evaluate(() => navigator.clipboard.writeText(""));
    const spacer = unmounted ? await page.evaluate((oldStart) => {
      const viewport = document.querySelector(".chat-messages")!;
      let style: HTMLStyleElement | null = null;
      // Wait until the original start node detaches (so capturePageAnchor has
      // already captured the full cross-message selection and prepend committed),
      // then push row 203 out of the viewport and remove the spacer as soon as
      // it detaches so it remounts within the same positioning cycle.
      const observer = new MutationObserver(() => {
        if (!style) {
          if (!oldStart.isConnected) {
            style = document.createElement("style");
            style.textContent = '[data-message-key="message:202"] { padding-bottom: 4000px; }';
            document.head.append(style);
          }
          return;
        }
        const hasEnd = Array.from(viewport.querySelectorAll("[data-message-key]"))
          .some(el => (el as HTMLElement).dataset.messageKey === "message:203");
        if (!hasEnd) {
          observer.disconnect();
          (window as unknown as { __endUnmountedDuringCycle?: boolean }).__endUnmountedDuringCycle = true;
          style.remove();
        }
      });
      observer.observe(viewport, { childList: true, subtree: true });
      return true;
    }, initial!) : false;
    await pages[0].fulfill({ json: { messages: Array.from({ length: 200 }, (_, i) => row(i)),
      oldest_loaded_seq: 0, has_more_messages: false } });
    await expect.poll(() => initial!.evaluate(node => node.isConnected)).toBe(false);
    await expect(start).toBeInViewport();
    if (spacer) {
      await expect.poll(() => page.evaluate(() =>
        Boolean((window as unknown as { __endUnmountedDuringCycle?: boolean }).__endUnmountedDuringCycle))).toBe(true);
    }
    await expect.poll(read).toEqual(before);
    await page.keyboard.press("Control+c");
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(copied);
    if (unmounted) {
      await page.evaluate(() => document.getSelection()?.removeAllRanges());
      await expect.poll(() => page.evaluate(() => document.getSelection()?.rangeCount ?? 0)).toBe(0);
    }
    return;
  }
  if (scenario.startsWith("empty-")) {
    const button = scroller.getByRole("button", { name: "Loading earlier messages…" });
    await button.focus();
    const composer = page.locator(".chat-input-bar textarea");
    if (scenario === "empty-moved") await composer.focus();
    if (scenario !== "empty-boundary") await scroller.evaluate(node => { node.scrollTop = 180; });
    const marker = scroller.getByText("History row 205", { exact: true });
    await expect(marker).toBeInViewport();
    const initial = (await marker.boundingBox())!.y;
    await pages[0].fulfill({ json: { messages: [], oldest_loaded_seq: null, has_more_messages: false } });
    await expect(button).toHaveCount(0);
    await expect(scenario === "empty-moved" ? composer : scroller).toBeFocused();
    if (scenario === "empty-boundary") {
      expect(await scroller.evaluate(node => node.scrollTop)).toBe(0);
      await expect(scroller.getByText("History row 200", { exact: true })).toBeInViewport();
    } else {
      await expect.poll(async () => Math.abs((await marker.boundingBox())!.y - initial)).toBeLessThanOrEqual(2);
    }
    expect(pages).toHaveLength(1);
    return;
  }
  if (scenario.startsWith("motion-")) {
    const kind = scenario.split("-")[1];
    const trial = (delayed: boolean) => motionTrial(page, scroller, kind, () => pages.at(-1)!.fulfill({ json: {
      messages: Array.from({ length: 200 }, (_, index) => row(index)), oldest_loaded_seq: 0, has_more_messages: false,
    } }), delayed);
    const early = await trial(false);
    await page.evaluate(() => localStorage.clear());
    await page.setViewportSize({ width: 1366, height: 850 });
    await openHistory();
    await scroller.press("Home");
    await expect.poll(() => pages.length).toBe(2);
    const control = await trial(true);
    await writeFile(test.info().outputPath("motion-" + kind + ".json"), JSON.stringify({ early, control }));
    for (const { offsets, events } of [early, control]) {
      if (kind === "inertia") {
        const release = events.find(event => event.kind === "touchend");
        expect(release).toBeDefined();
        const after = events.slice(events.indexOf(release!) + 1);
        const stop = after.find(event => event.kind === "scrollend");
        expect(stop, "native scroll ends before prepend").toBeDefined();
        expect(after.some(event => event.kind === "scroll" && event.at > release!.at &&
          event.at <= stop!.at && event.top < release!.top - 10), "native scroll continues after release").toBe(true);
        expect(stop!.top, "the flick reaches the loaded start before prepend").toBe(0);
      }
      expect(offsets.at(-1)! - offsets[0]).toBeGreaterThan(70);
      expect(offsets.every((value, i) => !i || value >= offsets[i - 1] - 2), JSON.stringify(offsets)).toBe(true);
    }
    expect(early.focused && control.focused).toBe(true);
    expect(Math.abs(early.offsets.at(-1)! - control.offsets.at(-1)!)).toBeLessThanOrEqual(2);
    expect(pages).toHaveLength(2);
    return;
  }
  if (scenario.startsWith("frames-")) {
    const count = scenario.endsWith("-15") ? 15 : 200;
    await expect(scroller.getByText("History row 200", { exact: true })).toBeInViewport();
    const trace = await scroller.evaluateHandle((viewport) => {
      const samples: { time: number; offset: number | null; mounted: number; scroll: number }[] = [];
      let frame = 0;
      const sample = () => {
        const row = viewport.querySelector('[data-message-key="message:200"]');
        const rect = row?.getBoundingClientRect();
        const port = viewport.getBoundingClientRect();
        const offset = rect && rect.bottom > port.top && rect.top < port.bottom &&
          row?.textContent?.includes("History row 200") ? rect.top - port.top : null;
        samples.push({ time: performance.now(), offset, mounted: viewport.querySelectorAll("[data-message-key]").length,
          scroll: viewport.scrollTop });
      };
      const observer = new ResizeObserver(sample);
      observer.observe(viewport.querySelector("[data-chat-rows]")!);
      const tick = () => { sample(); frame = requestAnimationFrame(tick); };
      tick();
      return () => { observer.disconnect(); cancelAnimationFrame(frame); return samples; };
    });
    const json = { messages: Array.from({ length: count }, (_, index) => row(200 - count + index)),
      oldest_loaded_seq: 200 - count, has_more_messages: false };
    await verifyPaint(page, scroller.getByText("History row 200", { exact: true }), async () => {
      await pages[0].fulfill({ json });
      await expect(scroller.getByText("Loading earlier messages…")).toHaveCount(0);
      await expect.poll(() => scroller.evaluate(node => node.scrollTop)).toBeGreaterThan(0);
      await page.evaluate(async () => {
        for (let i = 0; i < 40; i++) await new Promise<number>(requestAnimationFrame);
      });
    });
    const samples = await trace.evaluate(stop => stop());
    const bytes = Buffer.byteLength(JSON.stringify(json));
    await writeFile(test.info().outputPath("history-frames.json"), JSON.stringify({ samples, bytes }));
    expect(samples.at(-1)!.mounted).toBeLessThan(60);
    const offsets = samples.map(sample => sample.offset);
    expect(offsets).not.toContain(null);
    expect(Math.max(...offsets.map(offset => Math.abs(offset! - offsets[0]!)))).toBeLessThanOrEqual(2);
    expect(pages).toHaveLength(1);
    return;
  }
  if (scenario === "jump-latest") {
    const jump = page.getByRole("button", { name: "Jump to latest" });
    const gap = () => scroller.evaluate((element) => element.scrollHeight - element.clientHeight - element.scrollTop);
    await expect(jump).toBeVisible();
    const gate = await page.evaluateHandle(holdAnimationFrames);
    try {
      await jump.press("Enter");
      await expect(jump).toHaveCount(0);
      expect(await gap()).toBeGreaterThan(1000);

      const before = await scroller.evaluate((element) => element.scrollHeight);
      await pages[0].fulfill({ json: { messages: Array.from({ length: 40 }, (_, index) => row(160 + index)),
        oldest_loaded_seq: 160, has_more_messages: true } });
      await expect(scroller.getByRole("button", { name: "Load earlier messages" })).toBeAttached();
      await expect.poll(() => scroller.evaluate((element) => element.scrollHeight)).toBeGreaterThan(before + 100);
      expect(await gap()).toBeGreaterThan(1000);
      const remaining = await gate.evaluate((queued) => {
        queued.flush();
        const element = document.querySelector(".chat-messages")!;
        return element.scrollHeight - element.clientHeight - element.scrollTop;
      });
      expect(remaining).toBeLessThanOrEqual(2);
    } finally {
      await gate.evaluate((queued) => queued.release());
      await gate.dispose();
    }

    socket.send(JSON.stringify({ type: "status", session_id: session.id, status: "running" }));
    socket.send(JSON.stringify({ type: "assistant_delta", session_id: session.id, content: "Live while returning to latest" }));
    await expect(scroller.getByTestId("streaming-text")).toContainText("Live while returning to latest");
    await expect.poll(gap).toBeLessThanOrEqual(2);
    await expect(scroller.getByTestId("streaming-text")).toBeInViewport();
    await expect(pages).toHaveLength(1);
    return;
  }
  if (scenario === "live-footer") {
    socket.send(JSON.stringify({ type: "status", session_id: session.id, status: "running" }));
    socket.send(JSON.stringify({ type: "assistant_delta", session_id: session.id,
      content: Array.from({ length: 160 }, (_, index) => `Live paragraph ${index + 1}.\n\n`).join("") }));
    await expect(scroller.getByTestId("streaming-text")).toContainText("Live paragraph 160.");
    await scroller.hover();
    const gap = () => scroller.evaluate((element) => element.scrollHeight - element.clientHeight - element.scrollTop);
    await page.mouse.wheel(0, 100000);
    await expect.poll(gap).toBeLessThanOrEqual(2);
    await page.mouse.wheel(0, -1000);
    await expect.poll(gap).toBeGreaterThan(950);
    const track = await scroller.evaluateHandle((viewport) => {
      function passage(marker: string) {
        const text = viewport.querySelector(".msg-streaming-text")?.firstChild;
        if (!(text instanceof Text)) return undefined;
        const index = text.data.indexOf(marker);
        if (index === -1) return undefined;
        const range = document.createRange();
        range.setStart(text, index); range.setEnd(text, index + marker.length);
        return range.getBoundingClientRect();
      }
      const view = viewport.getBoundingClientRect();
      const anchor = Array.from({ length: 160 }, (_, index) => `Live paragraph ${index + 1}.`).find((marker) => {
        const box = passage(marker);
        return !!box && box.top > view.top + 30 && box.bottom < view.bottom;
      });
      if (!anchor) throw new Error("A live passage did not reach the reading viewport");
      const offset = passage(anchor)!.top - view.top;
      const savedRowInView = Array.from(viewport.querySelectorAll("[data-message-key]")).some((row) => {
        const box = row.getBoundingClientRect();
        return box.top < view.bottom && box.bottom > view.top;
      });
      const samples: (number | null)[] = [];
      let frame = 0;
      const sample = () => {
        const box = passage(anchor);
        const view = viewport.getBoundingClientRect();
        samples.push(box && box.top >= view.top && box.bottom <= view.bottom ? box.top - view.top - offset : null);
        frame = requestAnimationFrame(sample);
      };
      sample();
      return { savedRowInView, stop: () => { cancelAnimationFrame(frame); return samples; } };
    });
    try {
      expect(await track.evaluate((reading) => reading.savedRowInView)).toBe(false);
      const before = await scroller.evaluate((element) => element.scrollHeight);
      await pages[0].fulfill({ json: { messages: Array.from({ length: 40 }, (_, index) => row(160 + index)),
        oldest_loaded_seq: 160, has_more_messages: false } });
      await expect(scroller.getByText("Loading earlier messages…")).toHaveCount(0);
      await expect.poll(() => scroller.evaluate((element) => element.scrollHeight)).toBeGreaterThan(before + 100);
      await scroller.evaluate(async () => {
        for (let frame = 0; frame < 40; frame++) await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
      });
      const offsets = await track.evaluate((reading) => reading.stop());
      expect(offsets.filter((offset) => offset === null || Math.abs(offset) > 2)).toEqual([]);
    } finally {
      await track.evaluate((reading) => reading.stop());
      await track.dispose();
    }
    expect(pages).toHaveLength(1);
    return;
  }
  let releaseFont!: () => void;
  if (lateFont) {
    const gate = new Promise<void>(resolve => { releaseFont = resolve; });
    await page.route("**/late-history.woff2", async route => {
      await gate;
      await route.fulfill({ path: "node_modules/@fontsource/ibm-plex-mono/files/ibm-plex-mono-latin-400-normal.woff2",
        contentType: "font/woff2" });
    });
    await page.addStyleTag({ content: `
      @font-face { font-family: LateHistory; src: url(/late-history.woff2); font-display: swap; size-adjust: 180%; }
      [data-message-key="message:203"] .msg-content p:nth-of-type(${takeover ? "49" : "-n+10"}) { font-family: LateHistory, sans-serif; }
    ` });
  }
  const anchor = deep ? scroller.getByRole("heading", { name: "Paragraph 50", exact: true }) :
    scroller.getByText("History row 200", { exact: true });
  if (deep) {
    await expect(anchor).toBeAttached();
    await scroller.press("PageDown");
    await scroller.evaluate(async () => {
      for (let frame = 0; frame < 18; frame++) await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
    });
    await anchor.evaluate((element) => element.scrollIntoView({ block: "center" }));
    if (illustrated) {
      const image = scroller.getByRole("img", { name: "diagram" });
      await expect(image).toBeVisible();
      await scroller.evaluate(node => { node.scrollTop += 115; });
      await expect.poll(() => image.evaluate(img => {
        const port = img.closest(".chat-messages")!.getBoundingClientRect();
        return document.elementFromPoint(port.left + port.width / 2, port.top + port.height / 2) === img;
      })).toBe(true);
    }
    await expect.poll(async () => {
      const paragraph = await anchor.boundingBox(), viewport = await scroller.boundingBox();
      return !!paragraph && !!viewport && paragraph.y >= viewport.y && paragraph.y + paragraph.height <= viewport.y + viewport.height;
    }).toBe(true);
    expect(await scroller.locator('[data-message-key="message:203"]').evaluate((element) =>
      element.getBoundingClientRect().top - element.closest(".chat-messages")!.getBoundingClientRect().top)).toBeLessThan(-2000);
  }
  await expect(anchor).toBeVisible();
  if (lateFont) await expect.poll(() => page.evaluate(() => document.fonts.status)).toBe("loading");
  const original = deep ? await scroller.locator('[data-message-key="message:203"]').elementHandle() : null;
  const originalHeight = lateFont ? (await original!.boundingBox())!.height : 0;
  const offset = async () => (await anchor.boundingBox())!.y - (await scroller.boundingBox())!.y;
  if (selected) {
    await page.context().grantPermissions(["clipboard-read", "clipboard-write"]);
    await anchor.evaluate(heading => {
      const text = document.createTreeWalker(heading, NodeFilter.SHOW_TEXT).nextNode()!;
      document.getSelection()!.setBaseAndExtent(text, 12, text, 0);
    });
    expect(await page.evaluate(() => document.getSelection()?.toString())).toBe("Paragraph 50");
  }
  const passage = deep ? await scroller.evaluateHandle(viewport => {
    const samples: { offset: number | null; visible: boolean; scroll: number; extent: number;
      first?: string; last?: string; index?: string; fonts: string; at: number }[] = [];
    let frame = 0;
    const sample = () => {
      const heading = [...viewport.querySelectorAll("h3")].find(node => node.textContent === "Paragraph 50");
      const box = heading?.getBoundingClientRect();
      const port = viewport.getBoundingClientRect();
      const rows = viewport.querySelectorAll<HTMLElement>("[data-index]");
      samples.push({ offset: box ? box.top - port.top : null, visible: !!box && box.top >= port.top && box.bottom <= port.bottom,
        scroll: viewport.scrollTop, extent: viewport.scrollHeight, first: rows[0]?.dataset.index,
        last: rows[rows.length - 1]?.dataset.index, index: heading?.closest<HTMLElement>("[data-index]")?.dataset.index,
        fonts: document.fonts.status, at: performance.now() });
      frame = requestAnimationFrame(sample);
    };
    sample();
    return () => { cancelAnimationFrame(frame); return samples; };
  }) : null;
  const before = await offset();
  for (const seq of [261, 262]) socket.send(JSON.stringify({ ...row(seq), type: "assistant_text", session_id: session.id }));
  // Hold browser scheduling, not product helpers. This exposes a reader's
  // navigation between a merge's first position and its queued correction.
  const gate = scenario === "interrupted" ? await page.evaluateHandle(holdAnimationFrames) : null;
  try {
    const mergeAndObserve = async () => {
      const oldest = selected ? 0 : deep ? 120 : 196;
      await pages[0].fulfill({ json: {
        messages: childOnly ? Array.from({ length: 200 - oldest }, (_, index) => ({ ...row(index + oldest), runtime_metadata: identity("helper") })) :
        [{ role: "system", type: "native_subagent", seq: oldest,
          runtime_metadata: identity("helper"), tool_input: { ...helper, status: "completed" } },
        ...Array.from({ length: 199 - oldest }, (_, index) => row(index + oldest + 1))],
        oldest_loaded_seq: oldest, has_more_messages: false,
      } });
      if (gate) {
        await expect.poll(async () => {
          await gate.evaluate(queued => queued.flush());
          return scroller.getByText("Loading earlier messages…").count();
        }).toBe(0);
      } else await expect(scroller.getByText("Loading earlier messages…")).toHaveCount(0);
      if (lateFont) {
        const body = scroller.locator('[data-message-key="message:203"]');
        // The header can already be outside the mounted range. Wait for the
        // saved row to reach its new list index before swapping the font.
        await expect.poll(() => body.evaluate(row => Number(row.closest("[data-index]")?.getAttribute("data-index"))))
          .toBeGreaterThan(70);
        await page.evaluate(async () => {
          for (let i = 0; i < 8; i++) await new Promise<number>(requestAnimationFrame);
        });
        if (takeover) {
          const next = scroller.getByRole("heading", { name: "Paragraph 49", exact: true });
          await expect(next).toBeInViewport();
          const oldTop = await next.evaluate(element => {
            const text = document.createTreeWalker(element, NodeFilter.SHOW_TEXT).nextNode()!;
            document.getSelection()!.setBaseAndExtent(text, 0, text, 12);
            return element.getBoundingClientRect().top;
          });
          await passage!.evaluate(stop => stop());
          releaseFont();
          await page.evaluate(async () => {
            await document.fonts.ready;
            for (let i = 0; i < 30; i++) await new Promise<number>(requestAnimationFrame);
          });
          expect((await body.boundingBox())!.height).toBeGreaterThan(originalHeight + 10);
          expect(await page.evaluate(() => document.getSelection()?.toString())).toBe("Paragraph 49");
          expect(Math.abs((await next.boundingBox())!.y - oldTop)).toBeLessThanOrEqual(2);
          return;
        }
        releaseFont();
        await page.evaluate(() => document.fonts.ready);
        expect((await body.boundingBox())!.height).toBeGreaterThan(originalHeight + 10);
      }
      if (gate) {
        await expect.poll(async () => {
          const top = await scroller.evaluate((element) => element.scrollTop);
          if (top > 100) return top;
          await gate.evaluate((queued) => queued.flush());
          return scroller.evaluate((element) => element.scrollTop);
        }).toBeGreaterThan(100);
        // Controlled wheel signal and synchronous displacement avoid mistaking
        // Chromium's own animated key motion for a stale application write.
        const reading = await scroller.evaluate((element) => {
          element.dispatchEvent(new WheelEvent("wheel", { deltaY: -80, bubbles: true }));
          element.scrollTop -= 80;
          return element.scrollTop;
        });
        for (let step = 0; step < 4; step++) await gate.evaluate((queued) => queued.flush());
        expect(Math.abs(await scroller.evaluate((element) => element.scrollTop) - reading)).toBeLessThanOrEqual(2);
      } else {
        await expect(anchor).toBeVisible();
        await expect.poll(async () => Math.abs(await offset() - before)).toBeLessThanOrEqual(2);
        if (deep) {
          if (!childOnly && !selected) expect(await original!.evaluate((element) => element.isConnected), "large prepend must exercise a remounted anchor").toBe(false);
          const drift = await anchor.evaluate(async (element, initial) => {
            let maximum = 0;
            for (let frame = 0; frame < 30; frame++) {
              await new Promise<void>((resolve) => requestAnimationFrame(() => resolve()));
              maximum = Math.max(maximum, Math.abs(element.getBoundingClientRect().top - initial));
            }
            return maximum;
          }, (await scroller.boundingBox())!.y + before);
          expect(drift, "the calibrated paragraph remains stable after the merge").toBeLessThanOrEqual(2);
          const samples = await passage!.evaluate(stop => stop());
          await writeFile(test.info().outputPath("passage.json"), JSON.stringify(samples));
          expect(samples.filter(sample => !sample.visible || Math.abs(sample.offset! - before) > 2)).toEqual([]);
          if (selected) {
            expect(await page.evaluate(() => document.getSelection()?.toString())).toBe("Paragraph 50");
            await page.keyboard.press("Control+c");
            await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe("Paragraph 50");
          }
        }
      }
    };
    if (lateFont && !takeover) await verifyPaint(page, anchor, mergeAndObserve);
    else await mergeAndObserve();
    if (deep) await scroller.press("Home");
    await expect(scroller.locator(".subagent-card")).toHaveCount(1);
    expect(pages).toHaveLength(1);
  } finally { releaseFont?.(); if (gate) { await gate.evaluate((queued) => queued.release()); await gate.dispose(); } }
});
}
});
}
