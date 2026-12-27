import { expect, test } from "./test";
import { accountToken, openAsCurrentAccount } from "./current-account";

// First-reveal failures can disappear on replay when the layout settles on a different frame.
test.use({ trace: "retain-on-failure" });

test("typed ACP import and reload expand only the effective saved message parts", async ({ page, request }) => {
  const name = "Imported ACP message";
  const text = "开始" + "abcd".repeat(8749) + "结尾";
  const part = (seq: number, content: string, append = false) => ({
    role: "system", type: "text", seq, content,
    runtime_metadata: { request_id: "request", attempt_id: "attempt", record: { version: 1,
      source: { kind: "acp", session_id: "native", root_session_id: "native" } } },
    tool_input: { acp_session_message: { message_id: "note",
      ...(append ? { mode: "append" } : { mode: "patch", replace_content: true }) } },
  });
  const imported = await request.post("http://localhost:8765/api/sessions/import", {
    headers: { Authorization: `Bearer ${accountToken()}` },
    data: { name, backend: "antigravity-cli", typed_transcript: true,
      messages: [part(0, "old".repeat(10000)), part(1, text), part(2, " + ", true), part(3, "尾".repeat(9000), true)] },
  });
  expect(imported.status()).toBe(201);
  const { id } = await imported.json();
  const reads: string[] = [];
  page.on("request", (req) => {
    const url = new URL(req.url());
    if (/\/messages\/\d+$/.test(url.pathname)) reads.push(url.pathname + url.search);
  });
  await openAsCurrentAccount(page);
  for (const reload of [false, true]) {
    if (reload) await page.reload();
    await expect(page.locator(".conn-status.on")).toBeVisible();
    const session = page.locator(".session-item", { hasText: name });
    if (!await session.isVisible()) await page.locator(".agent-item", { hasText: "Octo" }).click();
    await session.click();
    const body = page.locator(".msg-system").filter({ has: page.getByText("Session message", { exact: true }) })
      .locator(".whitespace-pre-wrap");
    await expect(body).toContainText("开始");
    expect(await body.textContent()).not.toContain("结尾");
    expect(reads).toEqual([]);
    await page.getByRole("button", { name: "View full message", exact: true }).click();
    await expect(page.getByRole("button", { name: "Show preview", exact: true })).toBeAttached();
    expect(await body.textContent()).toBe(text + " + " + "尾".repeat(9000));
    expect(reads.splice(0)).toEqual([1, 3].map((seq) => `/api/sessions/${id}/messages/${seq}?view=browser`));
  }
});

test("typed ACP import keeps child blocks inside the card and restores structured text across history pages", async ({ page, request }) => {
  const name = "Paged ACP messages";
  const source = { kind: "acp", session_id: "root", root_session_id: "root" };
  const root = { request_id: "request", attempt_id: "attempt", record: { version: 1, source } };
  const child = { ...root, record: { version: 1, source: { ...source, session_id: "child" }, work: { card_id: "card" } } };
  const structured = { note: "saved".repeat(6000) };
  const block = { type: "resource", resource: { uri: "file:///note", text: "data".repeat(5000) } };
  const part = (seq: number, runtime_metadata: typeof root, content: unknown, append = false) => ({
    role: "system", type: "text", seq, content, runtime_metadata, tool_input: { acp_session_message: {
      message_id: "note", ...(append ? { mode: "append" } : { mode: "patch", replace_content: true }),
      ...(content === null ? { blocks: [block] } : {}),
    } },
  });
  // The initial 200 rows begin at the root append, with the child's status outside the window.
  const messages = [
    { role: "system", type: "native_subagent", seq: 0, runtime_metadata: child,
      tool_input: { task_id: "child", card_id: "card", status: "unknown" } },
    part(1, root, structured), part(2, root, " tail", true),
    ...Array.from({ length: 197 }, (_, i) => ({ role: "assistant", type: "text", seq: i + 3, content: `History ${i}` })),
    part(200, child, "Child message"), part(201, child, null, true),
  ];
  const imported = await request.post("http://localhost:8765/api/sessions/import", {
    headers: { Authorization: `Bearer ${accountToken()}` },
    data: { name, backend: "antigravity-cli", typed_transcript: true, messages },
  });
  expect(imported.status()).toBe(201);
  const { id } = await imported.json();
  await openAsCurrentAccount(page);
  await expect(page.locator(".conn-status.on")).toBeVisible();
  await page.locator(".agent-item", { hasText: "Octo" }).click();
  await page.locator(".session-item", { hasText: name }).click();
  const chat = page.locator(".chat-messages");
  const toggle = chat.locator(".subagent-summary-row");
  await toggle.click();
  await chat.getByText("View saved log").click();
  const details = chat.getByRole("region", { name: "Saved helper details" });
  await expect(details.getByText("Child message", { exact: true })).toBeVisible();
  const expand = { name: "View full message", exact: true };
  await expect(chat.getByRole("button", expand)).toHaveCount(1);
  await details.getByRole("button", expand).click();
  await expect(details.getByRole("button", { name: "Show preview" })).toBeAttached();
  const saved = await details.locator("pre").filter({ hasText: "file:///note" }).innerText();
  expect(JSON.parse(saved).acp_session_message.blocks).toEqual([block]);
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await toggle.click();
  const history = page.waitForResponse((res) => res.url().endsWith(`/sessions/${id}/messages?before_seq=2&view=browser`));
  await chat.press("Home");
  expect((await history).status()).toBe(200);
  const row = chat.locator('[data-message-key="message:1"]');
  await row.getByRole("button", expand).click();
  await expect(row.getByRole("button", { name: "Show preview" })).toBeAttached();
  expect(await row.locator(".msg-system .whitespace-pre-wrap").textContent()).toBe(JSON.stringify(structured, null, 2) + " tail");
});

test("cold presentation keeps the paused transcript tail still from first reveal", async ({ page, request }) => {
  const api = "http://localhost:8765/api";
  const headers = { Authorization: `Bearer ${accountToken()}` };
  const importSession = async (name: string, count: number) => {
    const messages = Array.from({ length: count }, (_, index) => ({
      role: index % 6 === 0 ? "user" : "assistant",
      type: "text",
      content: `${name} row ${index + 1}: A saved paragraph for reading and scroll measurements. ` +
        "The words and line breaks repeat at the same width in each revision.",
    }));
    const response = await request.post(`${api}/sessions/import`, { headers, data: { name, messages } });
    expect(response.ok()).toBe(true);
    return (await response.json()).id as string;
  };
  await importSession("Original chat", 1);
  const target = await importSession("Paused chat", 240);
  await page.route((url) => url.pathname === `/api/sessions/${target}`, async (route) => {
    const response = await route.fetch();
    const detail = await response.json();
    await route.fulfill({ response, json: { ...detail, dispatch_state: { ...detail.dispatch_state, paused: true } } });
  });
  await page.setViewportSize({ width: 1280, height: 800 });
  await openAsCurrentAccount(page);
  await expect(page.locator(".conn-status.on")).toBeVisible();
  await page.locator(".agent-item", { hasText: "Octo" }).click();
  await page.addStyleTag({ content: ".chat-messages { zoom: 1.1; } .msg-content { font: 14.5px/1.47 Arial, sans-serif; }" });
  await page.locator(".session-item", { hasText: "Original chat" }).click();
  await expect(page.locator(".chat-messages").getByText(/^Original chat row 1:/)).toBeVisible();
  await page.evaluate(async () => {
    await document.fonts.load("14.5px Arial");
    await document.fonts.ready;
  });

  const recorder = await page.evaluateHandle((id) => {
    let frame = 0;
    const offsets: (number | null)[] = [];
    const sample = () => {
      const viewport = document.querySelector(`[data-chat-session="${id}"] .chat-messages`);
      if (viewport && getComputedStyle(viewport).visibility === "visible") {
        const top = viewport.getBoundingClientRect().top;
        const height = viewport.querySelector('[data-viewport-type="element"]')?.getBoundingClientRect().height;
        const tail = Array.from(viewport.querySelectorAll(".msg-content p"))
          .find((row) => row.textContent?.startsWith("Paused chat row 240:"))?.getBoundingClientRect();
        offsets.push(height && tail && tail.top >= top && tail.bottom <= top + height + 1 ? tail.top : null);
      } else if (offsets.length) {
        offsets.push(null);
      }
      frame = requestAnimationFrame(sample);
    };
    frame = requestAnimationFrame(sample);
    return {
      count: () => offsets.length,
      stop: () => { cancelAnimationFrame(frame); return offsets; },
    };
  }, target);
  const viewport = page.locator(`[data-chat-session="${target}"] .chat-messages`);
  let offsets: (number | null)[];
  try {
    await page.locator(".session-item", { hasText: "Paused chat" }).click();
    await expect.poll(() => recorder.evaluate((value) => value.count())).toBeGreaterThanOrEqual(8);
  } finally {
    offsets = await recorder.evaluate((value) => value.stop());
    await recorder.dispose();
  }
  expect(offsets, "the same last paragraph is readable in every frame from reveal").not.toContain(null);
  const measured = offsets.filter((offset): offset is number => offset !== null);
  expect(Math.max(...measured) - Math.min(...measured)).toBeLessThanOrEqual(2);

  const box = (await viewport.boundingBox())!;
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2);
  await page.mouse.wheel(0, -270);
  await expect.poll(() => viewport.evaluate((el) => el.scrollHeight - el.clientHeight - el.scrollTop)).toBeGreaterThan(100);
  await expect(page.getByRole("button", { name: "Jump to latest" })).toBeVisible();
});
