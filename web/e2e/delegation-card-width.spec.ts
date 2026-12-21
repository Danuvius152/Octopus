import { isEmptyChatCollection, mockChatHttp, mockChatSocket, mockChatTest as test } from "./mock-chat";
import { backendCatalogFixture } from "../src/test-support/backendCatalog";
import { expect } from "./test";
import { enterAccountCredentials } from "./current-account";
import type { Message } from "../src/stores/sessionStore";
import type { Locator } from "@playwright/test";

test.use({ hasTouch: true });

async function checkRunningLayout(card: Locator) {
  await expect(card.getByText("running", { exact: true })).toHaveCount(1);
  await expect(card).not.toContainText(/Executing|Refresh status|Current status refreshed/);
  const geometry = await card.evaluate((element) => {
    const name = element.querySelector(".font-medium")!;
    const nameText = document.createRange();
    const target = name.lastChild!;
    const first = target.textContent!.indexOf("Vera");
    nameText.setStart(target, first);
    nameText.setEnd(target, first + 4);
    const header = name.parentElement!;
    const summary = header.nextElementSibling!.getBoundingClientRect();
    const status = name.nextElementSibling!.getBoundingClientRect();
    const actions = element.querySelector("button")!.getBoundingClientRect();
    return {
      nameSpace: name.getBoundingClientRect().right - nameText.getBoundingClientRect().right,
      overlap: Math.max(name.getBoundingClientRect().right - status.left, status.right - actions.left),
      gap: summary.top - header.getBoundingClientRect().bottom,
      overflow: element.scrollWidth - element.clientWidth,
    };
  });
  expect.soft(geometry.nameSpace).toBeGreaterThanOrEqual(0);
  expect(geometry.overlap).toBeLessThanOrEqual(0);
  expect(geometry.gap).toBeGreaterThanOrEqual(0);
  expect(geometry.gap).toBeLessThanOrEqual(3);
  expect(geometry.overflow).toBeLessThanOrEqual(1);
}

for (const width of [320, 390, 720, 1280]) {
  test(`delegation cards fit the chat and the parent can cancel an older unrendered round at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 });
    const session = { id: "card-width", agent_id: "card-agent", name: "Card width", backend: "codex",
      status: "idle", archived: false, working_dir: "/tmp", created_at: "2026-11-12T00:00:00Z" };
    const path = `test-data/${"long-directory-name/".repeat(30)}${"x".repeat(240)}.md`;
    const request = `Review this file: ${path}`;
    const messages: Message[] = [];
    for (const continued of [false, true]) {
      const call = continued ? "continued" : "asked";
      const metadata = { request_id: call, attempt_id: call, tool_call_id: call };
      messages.push({ role: "assistant", type: "tool_use", seq: messages.length + 1,
        tool_name: "mcp__ask_agent__ask", tool_use_id: call, runtime_metadata: metadata,
        tool_input: { ...(continued ? { delegation_id: "child" } : { name: "Vera" }), request, files: [path] } });
      messages.push({ role: "tool", type: "tool_result", seq: messages.length + 1, tool_use_id: call,
        content: "Delegation accepted", runtime_metadata: { ...metadata,
          receipt: { kind: "delegation", delegation_id: "child", work_id: call } } });
    }
    const background = { id: "bg", session_id: session.id, started_at: session.created_at, command: "echo read",
      description: path, status: "running", output_preview: "", has_output: false, preview_truncated: false };
    messages.push({ role: "assistant", type: "tool_use", seq: messages.length + 1, tool_name: "mcp__bg__run",
      tool_input: { command: background.command }, runtime_metadata: { request_id: "bg", attempt_id: "bg",
        tool_call_id: "bg", receipt: { kind: "bg", task_id: "bg" } } });
    const agent = "Vera" + "LongName".repeat(14);
    const rounds = ["continued", "asked"].map((work_id) => ({ delegation_id: "child", sub_session_id: "child", work_id,
      parent_session_id: session.id, target_agent_name: agent, target_agent_id: "vera", request, phase: "executing",
      state: "running", created_at: session.created_at, finished_at: null, error: null }));
    const earliest = { ...rounds[0], delegation_id: "early", sub_session_id: "early", work_id: "original",
      request: "Check the oldest task", created_at: "2026-11-10T00:00:00Z" };
    rounds.push(...Array.from({ length: 25 }, (_, index) => ({
      ...rounds[0], work_id: `finished-${index}`, state: "completed", request: "Finished review",
    })), earliest);
    const cancellations: unknown[] = [];
    let summaryReads = 0;
    const failure = "Summary storage temporarily unavailable for " + "worker".repeat(30) + ". Try later.";
    await mockChatHttp(page, (url) => url.pathname.startsWith("/api/"), async (route) => {
      const pathname = new URL(route.request().url()).pathname;
      const method = route.request().method();
      let data: unknown;
      if (method === "POST" && pathname === "/api/auth/login") data = { token: "card-token" };
      else if (method === "POST" && pathname === `/api/sessions/${session.id}/delegations/early/cancel`) {
        cancellations.push(route.request().postDataJSON());
        data = {};
      }
      else if (method === "POST" && pathname === `/api/sessions/${session.id}/bg-tasks/bg/cancel`) {
        data = { cancelled: true, task_id: background.id };
      }
      else if (method !== "GET") return route.fallback();
      else if (pathname === `/api/sessions/${session.id}/bg-task-summaries`) data = [background];
      else if (pathname === `/api/sessions/${session.id}/bg-task-summaries/bg`) {
        if (++summaryReads === 1) return route.fulfill({ status: 503, json: { detail: failure } });
        data = { ...background, status: "completed" };
      }
      else if (pathname === "/api/auth/state") data = { accounts_exist: true };
      else if (pathname === "/api/auth/identity") data = { user_id: "card-user", label: "Reader", is_admin: false };
      else if (pathname === "/api/agents") data = [{ id: session.agent_id, name: "Octo", backend: "codex", pinned: true, is_system: true }];
      else if (pathname === "/api/backends") data = backendCatalogFixture(["codex"], "codex");
      else if (pathname === "/api/sessions") data = [session];
      else if (pathname === `/api/sessions/${session.id}/delegations`) {
        let finished = 0;
        data = rounds.filter((row) => row.state === "running" || ++finished <= 25);
      }
      else if (pathname === `/api/sessions/${session.id}/delegations/early/rounds/original`) {
        earliest.state = "cancelled";
        data = earliest;
      }
      else if (pathname === `/api/sessions/${session.id}`) data = { ...session, messages, delegations: rounds,
        next_message_seq: messages.length + 1, oldest_loaded_seq: 1, has_more_messages: false,
        pending_questions: [], subagents: [], active_attempt: null,
        dispatch_state: { generation: "card-service", revision: 1, paused: false,
          active_request_id: null, active_operation: null, items: [] } };
      else if (pathname === `/api/sessions/${session.id}/submissions`) data = { items: [], next_cursor: null };
      else if (isEmptyChatCollection(pathname, [session.id])) data = [];
      return data === undefined ? route.fallback() : route.fulfill({ json: data });
    });
    let complete!: (index: number) => void;
    await mockChatSocket(page, "card-token", (socket) => {
      complete = (index) => {
        const delegation = rounds[index];
        delegation.state = "completed";
        socket.send(JSON.stringify({ type: "delegation_delivery", session_id: session.id, delegation }));
      };
    });
    await page.goto("/");
    await enterAccountCredentials(page, { username: "reader", password: "mock-password" });
    if (width < 768) await page.getByRole("button", { name: "Toggle sidebar", exact: true }).click();
    await page.locator(".agent-item", { hasText: "Octo" }).click();
    await page.locator(".session-item", { hasText: session.name }).click();
    const cards = page.locator(".agent-delegation-request");
    await expect(cards).toHaveCount(2);
    await expect(cards.nth(0)).toContainText("Asked Vera");
    await expect(cards.nth(1)).toContainText("Continued Vera");
    for (const card of await cards.all()) {
      await card.scrollIntoViewIfNeeded();
      const geometry = await card.evaluate((element) => {
        const card = element.getBoundingClientRect();
        const tool = element.parentElement!.querySelector(".msg-tool")!.getBoundingClientRect();
        return { left: card.left - tool.left, right: card.right - tool.right,
          overflow: element.scrollWidth - element.clientWidth };
      });
      expect.soft(geometry.left).toBeGreaterThanOrEqual(-1);
      expect.soft(geometry.right).toBeLessThanOrEqual(1);
      expect.soft(geometry.overflow).toBeLessThanOrEqual(1);
      await expect(card.getByTitle("Cancel delegation")).toBeVisible();
      await expect(card.getByTitle(`Open ${agent}'s session`)).toBeVisible();
      await checkRunningLayout(card);
      await expect(card.getByText(`files: ${path}`, { exact: true })).toBeVisible();
    }
    const scroller = page.locator(".chat-messages");
    const bg = scroller.locator(".octo-bgtask-chip");
    await bg.getByTitle("Cancel this background task").click();
    const bgRefresh = bg.getByRole("button", { name: "Refresh status" });
    await expect(bgRefresh).toBeEnabled();
    expect(await bg.evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
    await bgRefresh.tap();
    const diagnostic = bg.getByRole("button", { name: /Could not read summary.*HTTP 503/ });
    await expect(diagnostic).toContainText(failure);
    await diagnostic.tap();
    await expect(diagnostic).toHaveAttribute("aria-expanded", "true");
    const errorBox = await diagnostic.evaluate((node) => ({
      height: node.clientHeight, clipped: node.scrollHeight - node.clientHeight, overflow: node.scrollWidth - node.clientWidth,
    }));
    expect(errorBox.height).toBeGreaterThan(28);
    expect(errorBox.clipped).toBeLessThanOrEqual(1);
    expect(errorBox.overflow).toBeLessThanOrEqual(1);
    expect(await bg.evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
    await diagnostic.press("Enter");
    await expect(diagnostic).toHaveAttribute("aria-expanded", "false");
    expect(summaryReads).toBe(1);
    await bgRefresh.tap();
    await expect(bg).toContainText("bg · completed");
    await expect(diagnostic).toHaveCount(0);
    await expect(bgRefresh).toHaveCount(0);
    expect(await scroller.evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
    // The parent's loaded transcript contains neither the original request nor its receipt.
    await expect(scroller).not.toContainText(earliest.request);
    await page.getByRole("button", { name: "Delegation rounds" }).click();
    const dialog = page.getByRole("dialog", { name: "Delegation rounds" });
    const listed = dialog.locator(".agent-delegation-request");
    await expect(listed).toHaveCount(28);
    await expect(listed.first()).toContainText("continued");
    await expect(listed.last()).toContainText(earliest.request);
    await expect(listed.last()).toContainText("original");
    await listed.last().getByTitle("Cancel delegation").click();
    const confirm = listed.last().getByRole("button", { name: "Refresh status" });
    await expect(confirm).toBeEnabled();
    await checkRunningLayout(listed.last());
    expect(await dialog.evaluate((element) => element.scrollWidth - element.clientWidth)).toBeLessThanOrEqual(1);
    await confirm.press("Enter");
    await expect(listed).toHaveCount(27);
    expect(cancellations).toEqual([{ reason: "cancelled from UI", work_id: "original" }]);
    await expect(dialog.getByTitle("Cancel delegation")).toHaveCount(2);
    await dialog.getByRole("button", { name: "Close", exact: true }).click();
    await expect(scroller.getByTitle("Cancel delegation")).toHaveCount(2);
    await page.getByRole("button", { name: "Delegation rounds" }).click();
    await expect(listed).toHaveCount(27);
    complete(1);
    await expect(listed).toHaveCount(26);
    await expect(dialog.getByTitle("Cancel delegation")).toHaveCount(1);
    complete(0);
    await expect(listed).toHaveCount(25);
    await expect(dialog.getByTitle("Cancel delegation")).toHaveCount(0);
    await expect(listed.last()).toContainText("Work finished-22");
  });
}
