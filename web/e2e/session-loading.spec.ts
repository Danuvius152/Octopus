import { openAsCurrentAccount, accountToken } from "./current-account";
import { systemAgentId } from "./system-agent";
import { expect, test } from "./test";
import { deferred } from "../src/test-support/deferred";

test.use({ viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true });

test("long delegation replies fit the card with readable formatting", async ({ page, request }) => {
  const headers = { Authorization: `Bearer ${accountToken()}` };
  const endpoint = "http://localhost:8765/api/sessions";
  const agentId = await systemAgentId(request, endpoint, headers);
  const created = await request.post(endpoint, { headers, data: { agent_id: agentId, name: "Long delegation" } });
  expect(created.ok()).toBe(true);
  const { id } = await created.json();
  const hash = "0123456789abcdef".repeat(16);
  const text = `**复审结果** 已核对候选树 \`abcde\`。 ${hash}\n\n|项|结果|\n|---|---|\n|检查|${hash}|\n\n最后一行`;
  const base = `/api/sessions/${id}`;
  await page.route(`**${base}?view=browser`, async route => {
    const response = await route.fetch();
    await route.fulfill({ response, json: {
      ...await response.json(), next_message_seq: 1, oldest_loaded_seq: 0, has_more_messages: false,
      messages: [{ role: "user", type: "text", seq: 0, created_at: "2024-12-11T17:26:12Z",
        content: `[agent-reply:Vera delegation=review-child]\n${text}`,
        tool_input: { request_context: { source: "delegation", copied_return: { state: "done", delivery_state: "confirmed" } } },
      }],
    } });
  });
  await page.route("**/api/sessions/review-child/info", route => route.fulfill({ status: 404, json: {} }));
  await openAsCurrentAccount(page);
  await page.getByRole("button", { name: "Toggle sidebar", exact: true }).click();
  await page.locator(".agent-item", { hasText: "Octo" }).click();
  await page.locator(`.session-item[data-session-id="${id}"]`).click();
  const card = page.locator(".agent-delegation-card");
  const toggle = card.getByRole("button", { name: /Vera replied/ });
  await expect(toggle).toBeVisible();
  for (const width of [390, 320, 1600]) {
    await page.setViewportSize({ width, height: 844 });
    for (const expanded of [false, true]) {
      if (await toggle.getAttribute("aria-expanded") !== String(expanded)) await toggle.click();
      await expect(toggle).toHaveAttribute("aria-expanded", String(expanded));
      const overflow = await card.evaluate(node => {
        const row = node.closest(".msg-row")!;
        return Math.max(node.scrollWidth - node.clientWidth, row.scrollWidth - row.clientWidth);
      });
      expect(overflow).toBeLessThanOrEqual(1);
      await expect(card.locator("strong")).toHaveText("复审结果");
      await expect(card.locator("code")).toHaveText("abcde");
      await expect(card.getByText("最后一行", { exact: true })).toHaveCount(expanded ? 1 : 0);
    }
  }
});

test("mobile chat retains the draft and attachment across a visit to Usage", async ({ page, request }) => {
  const headers = { Authorization: `Bearer ${accountToken()}` };
  const endpoint = "http://localhost:8765/api/sessions";
  const agentId = await systemAgentId(request, endpoint, headers);
  const created = await request.post(endpoint, { headers, data: { agent_id: agentId, name: "Mobile draft" } });
  expect(created.ok()).toBe(true);
  const { id } = await created.json();
  const toggle = page.getByRole("button", { name: "Toggle sidebar", exact: true });
  const chat = page.locator(`.session-item[data-session-id="${id}"]`);
  await openAsCurrentAccount(page);
  await toggle.click();
  await page.locator(".agent-item", { hasText: "Octo" }).click();
  await chat.click();
  const input = page.locator(".chat-input-bar textarea");
  await input.fill("Keep this draft");
  await page.getByTestId("attachment-file-input").setInputFiles({
    name: "notes.txt", mimeType: "text/plain", buffer: Buffer.from("notes"),
  });
  const attachment = page.locator(".attachment-pending");
  await expect(attachment).toContainText("notes.txt");
  await expect(attachment).not.toContainText("uploading");
  await toggle.click();
  await page.getByTitle("Usage", { exact: true }).click();
  await expect(page.getByRole("button", { name: "Refresh usage" })).toBeEnabled();
  await toggle.click();
  await chat.click();
  await expect(input).toBeVisible();
  await expect(input).toHaveValue("Keep this draft");
  await expect(attachment).toContainText("notes.txt");
});

test("a missing startup module offers reload without blaming browser storage", async ({ page }) => {
  await page.route(/\/src\/App\.tsx/, route => route.fulfill({ status: 404 }), { times: 1 });
  await openAsCurrentAccount(page);
  await expect(page.getByRole("alert")).toContainText("Could not load Octopus");
  await page.getByRole("button", { name: "Reload Octopus" }).click();
  await expect(page.getByRole("button", { name: "Toggle sidebar", exact: true })).toBeVisible();
});

test("mobile creation acknowledges one submission and shows history before auxiliary data", async ({ page, request }) => {
  const headers = { Authorization: `Bearer ${accountToken()}` };
  const endpoint = "http://localhost:8765/api/sessions";
  const agentId = await systemAgentId(request, endpoint, headers);
  let releaseCreate!: () => void;
  let releaseBackground!: () => void;
  const creation = new Promise<void>((resolve) => { releaseCreate = resolve; });
  const background = new Promise<void>((resolve) => { releaseBackground = resolve; });
  let createdId: string | null = null;
  let submissions = 0;
  let backgroundEntered = false;
  let backgroundReleased = false;
  await page.route(`**/api/agents/${agentId}/sessions`, async (route) => {
    submissions++;
    await creation;
    const response = await route.fetch();
    const row = await response.json();
    createdId = row.id;
    await route.fulfill({ response, json: row });
  });
  await page.route("**/api/sessions/*/bg-task-summaries", async (route) => {
    if (!createdId || !route.request().url().includes(`/${createdId}/`)) return route.fallback();
    backgroundEntered = true;
    await background;
    await route.fulfill({ json: [] });
  });
  await page.route("**/api/sessions/*", async (route) => {
    if (new URL(route.request().url()).pathname !== `/api/sessions/${createdId}`) return route.fallback();
    const response = await route.fetch();
    const detail = await response.json();
    await route.fulfill({ response, json: { ...detail, message_count: 1,
      messages: [{ role: "assistant", type: "text", content: "History available while task details are pending", seq: 0 }],
      next_message_seq: 1, oldest_loaded_seq: 0, has_more_messages: false } });
  });
  try {
    await openAsCurrentAccount(page);
    await page.getByRole("button", { name: "Toggle sidebar", exact: true }).click();
    await page.locator(".agent-item", { has: page.locator(`[aria-label="New session for Octo"]`) }).click();
    await page.getByRole("button", { name: "New session for Octo", exact: true }).tap();
    await page.getByPlaceholder("Session name").fill("E2E mobile responsive creation");
    const button = page.getByRole("button", { name: "Create session", exact: true });
    const rect = await button.boundingBox();
    expect(rect).not.toBeNull();
    await button.tap();
    await expect(page.getByText("Creating session…", { exact: true })).toBeVisible();
    await expect(button).toBeDisabled();
    await page.touchscreen.tap(rect!.x + rect!.width / 2, rect!.y + rect!.height / 2);
    await expect.poll(() => submissions).toBe(1);
    releaseCreate();
    await expect(page.locator(".chat-header")).toContainText("E2E mobile responsive creation");
    await expect(page.getByText("History available while task details are pending", { exact: true })).toBeVisible();
    expect(backgroundEntered).toBe(true);
    expect(backgroundReleased).toBe(false);
    expect(submissions).toBe(1);
    expect(await page.evaluate(() => matchMedia("(hover: none)").matches)).toBe(true);
  } finally {
    releaseCreate(); releaseBackground(); backgroundReleased = true;
    await page.unrouteAll({ behavior: "wait" });
    if (createdId) await request.delete(`${endpoint}/${createdId}`, { headers });
  }
});

for (const kind of ["bg", "delegation"]) test(`late ${kind} receipt preserves selection and independent call details`, async ({ page, context, request }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  const headers = { Authorization: `Bearer ${accountToken()}` };
  const endpoint = "http://localhost:8765/api/sessions";
  const agentId = await systemAgentId(request, endpoint, headers);
  const created = await request.post(endpoint, { headers, data: { agent_id: agentId, name: "Delayed receipt" } });
  expect(created.ok()).toBe(true);
  const { id } = await created.json();
  const base = `/api/sessions/${id}`;
  const ref = base + "/messages/1";
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call",
    record: { version: 1, source: { kind: "claude", session_id: "root" } } };
  const tool_name = kind === "bg" ? "mcp__bg__run" : "mcp__ask_agent__ask";
  const tool = { tool_name, tool_use_id: "call", runtime_metadata };
  const result = { ...tool, role: "tool", type: "tool_result", seq: 1, is_error: false };
  const receipt = kind === "bg" ? { kind, task_id: "job" } : { kind, delegation_id: "child", work_id: "round" };
  const started = "2026-11-20T00:00:00Z";
  const messages = [
    { ...tool, role: "assistant", type: "tool_use", seq: 0, content: "",
      tool_input: kind === "bg" ? { command: "echo test" } : { name: "Vera", request: "review" } },
    { ...result, content: "Saved settle…", body_state: "preview", detail_ref: ref, tool_receipt_deferred: true },
  ];
  await page.route(`**${base}?view=browser`, async route => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...await response.json(), messages,
      oldest_loaded_seq: 0, next_message_seq: messages.length, has_more_messages: false } });
  });
  await page.route(`**${base}/bg-task-summaries`, route => route.fulfill({ json: [{
    id: "job", session_id: id, command: "echo test", description: "job", status: "completed",
    started_at: started, completed_at: started, exit_code: 0, output_preview: "", has_output: false, preview_truncated: false,
  }] }));
  await page.route(`**${base}/delegations`, route => route.fulfill({ json: [{
    delegation_id: "child", work_id: "round", sub_session_id: "child", parent_session_id: id,
    target_agent_id: "vera", target_agent_name: "Vera", request: "review", state: "completed",
    created_at: started, finished_at: started, error: null,
  }] }));
  const release = deferred<void>();
  let reads = 0;
  await page.route(`**${ref}?view=browser`, async route => {
    reads++;
    await release.promise;
    await route.fulfill({ json: { ...result, content: "Saved settlement", runtime_metadata: { ...runtime_metadata, receipt } } });
  });
  try {
    await openAsCurrentAccount(page);
    await page.getByRole("button", { name: "Toggle sidebar", exact: true }).click();
    await page.locator(".agent-item", { hasText: "Octo" }).click();
    await page.locator(`.session-item[data-session-id="${id}"]`).click();
    await page.getByRole("button", { name: /^Result/ }).press("Enter");
    const call = page.getByRole("button", { name: tool_name });
    await call.press("Enter");
    await expect(call).toBeFocused();
    const output = page.locator('[data-tool-field="message"]');
    await output.evaluate(el => document.getSelection()!.setBaseAndExtent(el.firstChild!, 9, el.firstChild!, 1));
    await expect(call).toBeFocused();
    release.resolve();
    const details = page.getByRole("button", { name: "Tool details", exact: true });
    await expect(details).toHaveAttribute("aria-expanded", "true");
    await expect(output).toHaveText("Saved settlement");
    await expect(call).toBeFocused();
    expect(await page.evaluate(() => document.getSelection()?.toString())).toBe("aved set");
    await page.keyboard.press("Control+c");
    await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe("aved set");
    await details.press("Enter");
    await expect(call).toHaveAttribute("aria-expanded", "true");
    await details.press("Enter");
    await expect(output).toHaveText("Saved settlement");
    expect(reads).toBe(1);
  } finally {
    release.resolve();
  }
});

for (const format of ["legacy", "paired"]) test(`folded background cards keep the reading position through list and exact retry (${format})`, async ({ page, request }) => {
  const headers = { Authorization: `Bearer ${accountToken()}` };
  const endpoint = "http://localhost:8765/api/sessions";
  const agentId = await systemAgentId(request, endpoint, headers);
  const created = await request.post(endpoint, { headers, data: { agent_id: agentId, name: "Background summaries" } });
  expect(created.ok()).toBe(true);
  const { id: sessionId } = await created.json();
  const ids = Array.from({ length: 200 }, (_, index) => `recent-${index}`);
  const missingId = "outside-window";
  const messages = [...ids, missingId].flatMap<unknown>((id, index) => {
    const call = { request_id: "summary-request", attempt_id: "summary-attempt", tool_call_id: id };
    const receipt = { kind: "bg", task_id: id };
    const tool = { tool_name: "mcp__bg__run", tool_use_id: id };
    const start = { ...tool, role: "assistant", type: "tool_use", content: "", tool_input: { command: "echo read" } };
    if (format === "legacy") return [{ ...start, seq: index, runtime_metadata: { ...call, receipt } }];
    const runtime_metadata = { ...call, record: { version: 1, source: { kind: "claude", session_id: "root" } } };
    return [
      { ...start, seq: index * 2, runtime_metadata },
      { ...tool, role: "tool", type: "tool_result", content: "Started " + id, seq: index * 2 + 1, is_error: false,
        runtime_metadata: { ...runtime_metadata, receipt } },
    ];
  });
  const summary = (id: string) => ({
    id, session_id: sessionId, command: "echo read", description: id, status: "completed",
    started_at: "2026-11-20T00:00:00Z", completed_at: "2026-11-20T00:01:00Z", exit_code: 0,
    output_preview: id === missingId ? "Recovered preview" : "", has_output: id === missingId,
    preview_truncated: id === missingId,
  });
  let finishList!: () => void;
  let finishMissing!: () => void;
  const heldList = new Promise<void>((resolve) => { finishList = resolve; });
  const heldMissing = new Promise<void>((resolve) => { finishMissing = resolve; });
  const requests: string[] = [];
  const base = `/api/sessions/${sessionId}`;
  const summaries = `${base}/bg-task-summaries`;
  const exact = `${summaries}/${missingId}`;
  await page.route(`**${base}?view=browser`, async (route) => {
    const response = await route.fetch();
    const detail = await response.json();
    await route.fulfill({ response, json: {
      ...detail, messages: [...messages, { role: "assistant", type: "text", content: "Reading after the task", seq: messages.length }],
      next_message_seq: messages.length + 1, oldest_loaded_seq: 0, has_more_messages: false,
    } });
  });
  await page.route(`**${base}/bg-task**`, async (route) => {
    const path = new URL(route.request().url()).pathname;
    let data: unknown = [];
    requests.push(path);
    if (path === summaries) { await heldList; data = ids.map(summary); }
    else if (path === exact) {
      if (requests.filter((url) => url === exact).length === 1) {
        await heldMissing;
        await route.fulfill({ status: 503, json: { detail: "Unavailable" } });
        return;
      }
      data = summary(missingId);
    }
    await route.fulfill({ json: data });
  });
  try {
    await openAsCurrentAccount(page);
    await page.getByRole("button", { name: "Toggle sidebar", exact: true }).click();
    await page.locator(".agent-item", { has: page.locator('[aria-label="New session for Octo"]') }).click();
    await page.locator(`.session-item[data-session-id="${sessionId}"]`).click();

    const anchor = page.getByText("Reading after the task", { exact: true });
    await expect(anchor).toBeVisible();
    const card = page.locator(".octo-bgtask-chip").last();
    await expect(card).toContainText("Output preview not read");
    expect(requests).toEqual([summaries]);
    const loading = await card.boundingBox();
    const rowHeight = (index = -1) => page.locator(".octo-bgtask-chip").nth(index)
      .evaluate(node => node.closest("[data-item-index]")!.getBoundingClientRect().height);
    const pendingHeight = await rowHeight();
    const beforeList = await rowHeight(-2);
    const top = (await anchor.boundingBox())!.y;
    finishList();
    await expect.poll(() => requests).toEqual([summaries, exact]);
    await expect(page.locator(".octo-bgtask-chip").nth(-2)).toContainText("bg · completed");
    expect(await rowHeight(-2)).toBe(beforeList);
    finishMissing();
    await expect(card).toContainText("Could not read summary");
    expect((await card.boundingBox())!.height).toBe(loading!.height);
    expect(Math.abs((await anchor.boundingBox())!.y - top)).toBeLessThanOrEqual(2);
    const retry = page.getByRole("button", { name: "Retry task summary" });
    const scroller = page.locator(".chat-messages");
    const viewport = (await scroller.boundingBox())!;
    await page.mouse.move(viewport.x + viewport.width / 2, viewport.y + viewport.height / 2);
    await page.mouse.wheel(0, -4000);
    await expect(retry).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Retry background task details" })).toHaveCount(0);
    const jump = page.getByRole("button", { name: "Jump to latest", exact: true });
    await jump.click();
    await expect(jump).toHaveCount(0);
    await expect.poll(() => scroller.evaluate((node) => Math.abs(node.scrollHeight - node.clientHeight - node.scrollTop))).toBeLessThanOrEqual(4);
    await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
    await expect(retry).toBeVisible();
    expect(requests).toEqual([summaries, exact]);
    const retryTop = (await anchor.boundingBox())!.y;
    await retry.click();
    await expect(card).toContainText("Recovered preview");
    await expect(card).toContainText("Preview truncated");
    expect((await card.boundingBox())!.height).toBe(loading!.height);
    expect(await rowHeight()).toBe(pendingHeight);
    expect(Math.abs((await anchor.boundingBox())!.y - retryTop)).toBeLessThanOrEqual(2);
    expect(requests).toEqual([summaries, exact, exact]);
    await page.getByRole("button", { name: "Tool details", exact: true }).last().click();
    await expect(page.locator("pre").filter({ hasText: "echo read" })).toBeVisible();
    if (format === "paired") await expect(page.getByText("Started " + missingId, { exact: true })).toBeVisible();
  } finally {
    finishList();
    finishMissing();
  }
});
