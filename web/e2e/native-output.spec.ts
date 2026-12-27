import { isEmptyChatCollection, mockChatHttp, mockChatSocket, mockChatTest as test } from "./mock-chat";
import { backendCatalogFixture } from "../src/test-support/backendCatalog";
import { expect, type WebSocketRoute } from "./test";
import { enterAccountCredentials } from "./current-account";
import type { Message } from "../src/stores/sessionStore";
import type { RuntimeMetadata, SubagentRun } from "../src/api";

/** Browser projection only; native I/O and SQLite ownership use the controlled
 * process regressions in test_codex_app_server_{questions,output}.py. */
test("native root and helper items stay separate through completion, reconnect and reload", async ({ page }) => {
  const session = { id: "native-browser", agent_id: "native-agent", name: "Native observation",
    backend: "codex", status: "running", archived: false, working_dir: "/tmp", created_at: "2026-11-01T00:00:00Z" };
  const identity = (thread: string, item: string | null): RuntimeMetadata => ({ request_id: "request", attempt_id: "attempt",
    native: { thread_id: thread, turn_id: "turn", item_id: item, root_thread_id: "root", root_turn_id: "turn" } });
  let helper: SubagentRun = { card_id: "helper-round", task_id: "helper", native_thread_id: "helper", native_turn_id: "turn",
    parent_thread_id: "root", runtime_metadata: identity("helper", null), name: "reviewer", status: "running",
    description: "/root/reviewer", summary: "", prompt: "", steps: [] };
  const messages: Message[] = [{ role: "assistant", type: "text", seq: 1, content: "Root progress",
    runtime_metadata: identity("root", "initial") }];
  let socket: WebSocketRoute;
  let connections = 0;
  let revision = 1;
  let done = false;
  let reconnectDetails = 0;
  let reconnectGeneration = 0;
  const detailReads: number[] = [];
  const nativeDetailsPrefix = `/api/sessions/${session.id}/native-details/`;
  let fullRecordReads = 0;
  let submissions = 0;
  await mockChatHttp(page, (url) => url.pathname.startsWith("/api/"), async (route) => {
    const path = new URL(route.request().url()).pathname;
    const method = route.request().method();
    let data: unknown;
    if (method === "POST" && path === "/api/auth/login") data = { token: "browser-token" };
    else if (method !== "GET") return route.fallback();
    else if (path === "/api/auth/state") data = { accounts_exist: true };
    else if (path === "/api/auth/identity") data = { user_id: "browser-user", label: "Operator", is_admin: false };
    else if (path === "/api/agents") data = [{ id: session.agent_id, name: "Octo", backend: "codex", pinned: true, is_system: true }];
    else if (path === "/api/backends") data = backendCatalogFixture(["codex"], "codex");
    else if (path === "/api/sessions") data = [{ ...session, status: done ? "idle" : "running" }];
    else if (path.startsWith(nativeDetailsPrefix)) {
      const anchorSegment = path.slice(nativeDetailsPrefix.length);
      if (!/^[0-9]+$/.test(anchorSegment)) return route.fallback();
      const anchor = Number(anchorSegment);
      if (!messages.some((row) => row.seq === anchor && row.runtime_metadata?.native?.thread_id === helper.native_thread_id)) {
        return route.fallback();
      }
      detailReads.push(anchor);
      const collected = messages.filter((row) => row.type === "text" && row.runtime_metadata?.native?.thread_id === "helper");
      data = { anchor_seq: anchor, child: helper, availability: collected.length ? "available" : "not_collected",
        messages: collected, next_after_seq: collected.at(-1)?.seq ?? null, has_more: false };
    }
    else if (path === `/api/sessions/${session.id}/messages/3`) {
      fullRecordReads += 1;
      data = { role: "system", type: "native_subagent", seq: 3, runtime_metadata: identity("helper", null),
        tool_input: { ...helper, name: "Complete saved helper record", description: "Complete saved description" } };
    }
    else if (path === `/api/sessions/${session.id}`) {
      const reconnected = reconnectGeneration > 0 && connections >= reconnectGeneration;
      if (reconnected) reconnectDetails += 1;
      data = { ...session, status: done ? "idle" : "running",
        active_attempt: done ? null : { request_id: "request", attempt_id: "attempt" },
        messages, next_message_seq: messages.at(-1)!.seq! + 1, oldest_loaded_seq: 1, has_more_messages: false,
        pending_questions: [], subagents: [{ ...helper, name: reconnected ? "/root/reviewer restored" : helper.name }],
        dispatch_state: { generation: "native-service", revision, paused: false, active_request_id: done ? null : "request",
          active_operation: done ? null : "message", items: [] } };
    }
    else if (path === `/api/sessions/${session.id}/submissions`) data = { items: [], next_cursor: null };
    else if (isEmptyChatCollection(path, [session.id])) data = [];
    return data === undefined ? route.fallback() : route.fulfill({ json: data });
  });
  await mockChatSocket(page, "browser-token", (ws) => {
    socket = ws;
    connections += 1;
  }, { session, receive: () => { submissions++; } });
  const send = (frame: Record<string, unknown>) => socket.send(JSON.stringify({ session_id: session.id, ...frame }));
  const open = async () => {
    await page.locator(".agent-item", { hasText: "Octo" }).click();
    await page.locator(".session-item", { hasText: session.name }).click();
    await expect(page.locator(".conn-status.on")).toBeVisible();
  };
  await page.goto("/");
  await enterAccountCredentials(page, { username: "reader", password: "mock-password" });
  await open();
  const card = page.locator(".subagent-card");
  // The status row is outside this window: the existing snapshot supplies its
  // anchor, without manufacturing a stored message or executable work.
  await expect(card).toHaveCount(1);
  await expect(card.locator(".subagent-name")).toHaveText("reviewer");
  await expect(card.locator(".subagent-summary-row")).not.toContainText("/root/reviewer");
  await card.locator(".subagent-summary-row").click();
  await expect(card.locator(".subagent-detail")).toContainText("/root/reviewer");
  await expect(card.getByText(/No saved reference/)).toBeVisible();
  expect(detailReads).toEqual([]);
  const originalShell = await card.elementHandle();
  send({ type: "assistant_delta", content: "Root partial", runtime_metadata: identity("root", "same") });
  send({ type: "assistant_delta", content: "Helper partial", runtime_metadata: identity("helper", "same") });
  await expect(page.locator('[data-testid="streaming-text"] .msg-streaming-text')).toHaveText("Root partial");
  await expect(card.locator(".subagent-summary")).toHaveText("Helper partial");
  await card.locator(".subagent-summary").evaluate(body => {
    const text = body.querySelector("span")!.firstChild!;
    document.getSelection()!.setBaseAndExtent(text, 0, text, 6);
  });
  const selected = () => page.evaluate(() => document.getSelection()?.toString());
  const source = identity("helper", "same");
  const child: Message = { role: "assistant", type: "text", seq: 2, content: "Helper saved answer",
    runtime_metadata: { ...source, native: { ...source.native!, phase: "final_answer" } } };
  messages.push(child);
  send({ ...child, type: "assistant_text" });
  await expect(card.locator(".subagent-summary")).toHaveText("Helper saved answer");
  await expect(card.getByText("Result", { exact: true })).toBeVisible();
  expect(await selected()).toBe("Helper");
  await expect(card.locator(".subagent-summary-row")).toHaveAttribute("aria-expanded", "true");
  expect(await originalShell!.evaluate((element) => element.isConnected && element === document.querySelector(".subagent-card"))).toBe(true);
  await expect(page.locator('[data-testid="streaming-text"] .msg-streaming-text')).toHaveText("Root partial");
  await expect(page.locator(".msg-assistant .msg-content")).not.toContainText(["Helper saved answer"]);
  helper = { ...helper, status: "completed" };
  const { runtime_metadata, ...details } = helper;
  const savedHelper: Message = { role: "system", type: "native_subagent", seq: 3, runtime_metadata, tool_input: details,
    body_state: "preview", detail_ref: `/api/sessions/${session.id}/messages/3` };
  messages.push(savedHelper);
  send({ type: "subagent", ...helper, seq: 3, body_state: savedHelper.body_state, detail_ref: savedHelper.detail_ref });
  await expect(card.locator(".subagent-summary-row")).toHaveAttribute("aria-expanded", "true");
  await expect(page.getByRole("button", { name: "View full message", exact: true })).toBeVisible();
  expect(await originalShell!.evaluate((element) => element.isConnected && element === document.querySelector(".subagent-card"))).toBe(true);
  expect(fullRecordReads, "keeping the shell open does not fetch its full saved record").toBe(0);
  const layout = await page.getByRole("button", { name: "View full message", exact: true }).evaluate((button) => {
    const control = button.getBoundingClientRect();
    const row = button.closest(".msg-row")!.getBoundingClientRect();
    const summary = button.parentElement!.querySelector(".subagent-summary-row")!.getBoundingClientRect();
    return { inside: control.left >= row.left && control.right <= row.right && control.top >= row.top && control.bottom <= row.bottom,
      overlaps: control.left < summary.right && control.right > summary.left && control.top < summary.bottom && control.bottom > summary.top };
  });
  expect(layout).toEqual({ inside: true, overlaps: false });
  const root: Message = { role: "assistant", type: "text", seq: 4, content: "Root final answer", runtime_metadata: identity("root", "same") };
  messages.push(root);
  send({ ...root, type: "assistant_text" });
  const questionText = "是否保留默认 triage 标签？\n- 保留默认标签（推荐）\n- 我要自定义标签";
  const question: Message = { role: "assistant", type: "text", seq: 5, content: questionText,
    runtime_metadata: identity("root", "async-question"), tool_input: { native_item: {
      type: "agentMessage", id: "async-question", questions: [{ title: "是否保留默认 triage 标签？",
        options: ["保留默认标签（推荐）", "我要自定义标签"] }],
    } } };
  messages.push(question);
  send({ ...question, type: "assistant_text" });
  const questionCard = page.getByRole("region", { name: "Question for you" });
  await expect(questionCard).toBeVisible();
  await expect(questionCard).toContainText("Reply in the message box. The agent may continue working while you reply.");
  await expect(questionCard).toContainText("保留默认标签（推荐）");
  await expect(questionCard).toContainText("我要自定义标签");
  await expect(questionCard.getByRole("button")).toHaveCount(0);
  revision += 1;
  done = true;
  send({ type: "dispatch_state", dispatch_state: { generation: "native-service", revision, paused: false, active_request_id: null, active_operation: null, items: [] } });
  send({ type: "status", status: "idle" });
  await expect(page.locator('[data-testid="streaming-text"]')).toHaveCount(0);
  await expect(card).toHaveClass(/subagent-completed/);
  await expect(card.getByText("/root/reviewer", { exact: true })).toBeVisible();
  await expect(card.getByText("Original task")).toHaveCount(0);
  await expect(card.locator(".subagent-step")).toHaveCount(0);
  await expect(card.locator(".subagent-status")).toHaveText("Completed");
  await expect(card.locator(".subagent-summary-row")).toHaveAttribute("aria-expanded", "true");
  expect(await selected()).toBe("Helper");
  expect(detailReads).toEqual([]);
  await card.getByText("View saved log").click();
  await expect(card.locator(".subagent-summary")).toHaveCount(0);
  const savedDetails = card.getByRole("region", { name: "Saved helper details" });
  await expect(savedDetails.getByText("Helper saved answer", { exact: true })).toBeVisible();
  await expect(savedDetails.getByText(/parent has consumed/)).toBeVisible();
  const detailText = savedDetails.getByText("Helper saved answer", { exact: true });
  const originalDetail = await detailText.elementHandle();
  await detailText.evaluate(element => {
    const text = element.firstChild!;
    document.getSelection()!.setBaseAndExtent(text, 7, text, 12);
  });
  expect(await selected()).toBe("saved");
  reconnectGeneration = connections + 1;
  socket!.close({ code: 1012, reason: "Original stream reconnect" });
  await expect.poll(() => connections).toBeGreaterThanOrEqual(reconnectGeneration);
  await expect.poll(() => reconnectDetails).toBeGreaterThan(0);
  // This name exists only in the reconnected HTTP snapshot. Its rendered
  // appearance proves that hydration applied; the old DOM cannot satisfy it.
  await expect(card.locator(".subagent-name")).toHaveText("reviewer restored");
  await expect(card.locator(".subagent-summary-row")).toHaveAttribute("aria-expanded", "true");
  await expect(savedDetails.getByText("Helper saved answer", { exact: true })).toBeVisible();
  await expect(savedDetails.getByRole("status")).toHaveCount(0);
  expect(await originalDetail!.evaluate(element => element.isConnected)).toBe(true);
  expect(await selected()).toBe("saved");
  await expect(card).toHaveCount(1);
  await card.getByText("Back to summary").click();
  await expect(card.locator(".subagent-summary")).toHaveText("Helper saved answer");
  await page.reload();
  await open();
  await expect(card).toHaveCount(1);
  await expect(card).toHaveClass(/subagent-completed/);
  await expect(card.locator(".subagent-summary")).toHaveText("Helper saved answer");
  await expect(page.locator(".msg-assistant .msg-content:not(.msg-async-question)")).toHaveText(["Root progress", "Root final answer"]);
  await expect(questionCard).toBeVisible();
  await expect(questionCard).toContainText("是否保留默认 triage 标签？");
  await card.locator(".subagent-summary-row").click();
  await card.getByText("View saved log").click();
  await expect(card.getByRole("region", { name: "Saved helper details" }).getByText("Helper saved answer", { exact: true })).toBeVisible();
  expect(detailReads.length).toBeGreaterThanOrEqual(2);
  expect(fullRecordReads).toBe(0);
  await page.getByRole("button", { name: "View full message", exact: true }).click();
  await expect(page.getByRole("region", { name: "Full saved helper record" })).toContainText("Complete saved description");
  expect(fullRecordReads).toBe(1);
  expect(submissions).toBe(0);
});
