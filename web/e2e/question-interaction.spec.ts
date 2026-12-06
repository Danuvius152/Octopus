import { antigravityCatalogFixture, backendCatalogFixture } from "../src/test-support/backendCatalog";
import { enterAccountCredentials } from "./current-account";
import { expect, type Page, type WebSocketRoute } from "./test";
import type { PendingQuestion } from "../src/stores/sessionStore";
import { isEmptyChatCollection, mockChatHttp, mockChatTest, routeMockChatSocket } from "./mock-chat";

// Browser projection and actual keyboard/pointer events. The original native
// Owner's deadline, cancellation and expiry arbitration use the process tests.
mockChatTest("optional input pauses only on user interaction and both pages read the paused projection", async ({ page, context }) => {
  const token = "optional-browser-token";
  const session = { id: "optional-browser", agent_id: "agent", name: "Optional interaction", backend: "codex",
    status: "running", archived: false, working_dir: "/working", created_at: "2026-11-04T00:00:00Z" };
  const sockets = new Map<Page, WebSocketRoute>();
  const sent = new Map<Page, Record<string, unknown>[]>();
  let question: PendingQuestion = { question_id: "initial", questions: [] };
  let seq = 1;
  const freshQuestion = (index: number) => {
    question = { question_id: `optional-${index}`, questions: [{ question: "Which route?", options: [{ label: "Harbor" }] }],
      request_id: "request", attempt_id: "attempt", interaction_policy: "human", wait_mode: "optional",
      deadline: new Date(Date.now() + 90_000).toISOString(), snoozed: false };
  };
  freshQuestion(0);
  const open = async (browser: Page, login = false) => {
    sent.set(browser, []);
    await mockChatHttp(browser, (url) => url.pathname.startsWith("/api/"), async (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      let data: unknown;
      if (path === "/api/auth/login" && request.method() === "POST") data = { token };
      else if (request.method() !== "GET") return route.fallback();
      else if (path === "/api/auth/state") data = { accounts_exist: true };
      else if (path === "/api/auth/identity") data = { user_id: "browser-user", label: "Operator", is_admin: false };
      else if (path === "/api/agents") data = [{ id: session.agent_id, name: "Octo", backend: "codex", pinned: true, is_system: true }];
      else if (path === "/api/backends") data = backendCatalogFixture(["codex"], "codex");
      else if (path === "/api/sessions") data = [session];
      else if (path === `/api/sessions/${session.id}/submissions`) data = { items: [], next_cursor: null };
      else if (path === `/api/sessions/${session.id}`) data = { ...session,
        messages: [{ role: "assistant", type: "question_request", seq, tool_use_id: question.question_id, tool_input: question }],
        next_message_seq: seq + 1, oldest_loaded_seq: seq, has_more_messages: false,
        active_attempt: { request_id: "request", attempt_id: "attempt" }, pending_questions: [question], subagents: [],
        dispatch_state: { generation: "service", revision: seq, paused: false, active_request_id: "request", active_operation: "message" as const, items: [] } };
      else if (isEmptyChatCollection(path, [session.id])) data = [];
      return data === undefined ? route.fallback() : route.fulfill({ json: data });
    });
    await routeMockChatSocket(browser, token, (socket) => sockets.set(browser, socket), (command, socket) => {
      if (command.type !== "snooze_question" || command.session_id !== session.id) return false;
      sent.get(browser)!.push(command);
      socket.send(JSON.stringify({ type: "command_receipt", session_id: session.id, operation: command.type,
        client_command_id: command.client_command_id, accepted: true }));
      return true;
    });
    await browser.goto("/");
    if (login) await enterAccountCredentials(browser, { username: "reader", password: "mock-password" });
    await expect(browser.locator(".agent-item", { hasText: "Octo" })).toBeVisible();
    await browser.locator(".agent-item", { hasText: "Octo" }).click();
    await browser.locator(".session-item", { hasText: session.name }).click();
    await expect(browser.locator(".msg-question:not(.msg-question-done)")).toBeVisible();
  };
  const second = await context.newPage();
  try {
    await open(page, true);
    for (const [index, gesture] of ["Tab", "Shift+Tab", "pointer", "typing"].entries()) {
      if (index > 0) {
        freshQuestion(index); seq += 1;
        await page.reload();
        await page.locator(".agent-item", { hasText: "Octo" }).click();
        await page.locator(".session-item", { hasText: session.name }).click();
      }
      const form = page.locator(".msg-question:not(.msg-question-done)");
      const input = form.getByPlaceholder("Or type your own answer…");
      await expect(input).toBeVisible();
      await input.evaluate((node) => node.focus());
      await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
      const snoozes = () => sent.get(page)!.filter((entry) => entry.type === "snooze_question" && entry.question_id === question.question_id);
      expect(snoozes()).toHaveLength(0);
      if (gesture === "Tab" || gesture === "Shift+Tab") {
        await form.evaluate((node, after) => {
          const marker = document.createElement("button"); marker.id = "outside-form"; marker.textContent = "Outside form";
          if (after) node.after(marker); else node.before(marker);
          marker.focus();
        }, gesture === "Shift+Tab");
        await page.keyboard.press(gesture);
        await expect.poll(() => form.evaluate((node) => node.contains(document.activeElement))).toBe(true);
      } else if (gesture === "pointer") await form.locator(".question-header").click();
      else await input.press("a");
      await expect.poll(() => snoozes().length).toBe(1);
      expect(snoozes()[0]).toMatchObject({ session_id: session.id, request_id: "request", attempt_id: "attempt",
        generation: "service", client_command_id: expect.any(String) });
      await input.press("b");
      expect(snoozes()).toHaveLength(1);
    }
    // Authority arrives as a separate original event; a send alone did not
    // change the fixed deadline. A second page then reads the saved projection.
    await expect(page.getByText(/Automatic expiry paused/)).toHaveCount(0);
    question = { ...question, deadline: null, snoozed: true }; seq += 1;
    sockets.get(page)!.send(JSON.stringify({ type: "question_snoozed", session_id: session.id, seq,
      question_id: question.question_id, request_id: "request", attempt_id: "attempt", deadline: null, snoozed: true }));
    await expect(page.getByText(/Automatic expiry paused/)).toBeVisible();
    await open(second);
    await expect(second.getByText(/Automatic expiry paused/)).toBeVisible();
    expect(sent.get(second)!.filter((entry) => entry.type === "snooze_question")).toHaveLength(0);
  } finally { await second.close(); }
});

mockChatTest("Antigravity form preserves an edited multiline value and loads saved reply dispositions", async ({ page }) => {
  const token = "form-browser-token";
  const session = { id: "form-browser", agent_id: "form-agent", name: "Native form", backend: "antigravity-cli",
    status: "running", archived: false, working_dir: "/working", created_at: "2026-11-04T00:00:00Z" };
  const base = `/api/sessions/${session.id}`;
  const question = { question_id: "native-form", message_seq: 2, request_id: "request", attempt_id: "attempt",
    answer_target: "human", interaction_policy: "human", wait_mode: "blocking", questions: [], form: {
      version: 1, message: "Review these notes.", source: { scope: "root", session_id: "root", label: "Antigravity" },
      requested_schema: { type: "object", title: "Review details", description: "Draft context\nVisible to the reviewer.",
        required: ["note", "decision", "count", "ratio"], properties: {
          note: { type: "string", title: "Notes", default: "First\nsecond" },
          decision: { type: "string", title: "Decision", oneOf: [{ const: "decision-value", title: "Choose…" }] },
          count: { type: "integer", title: "Count" },
          ratio: { type: "number", title: "Ratio", maximum: 1 },
        } },
    } };
  const result = { role: "system", type: "result", seq: 1, content: { kind: "outcome", status: "success", operation: "message" } };
  const evidence = { version: 1, current: Array.from({ length: 300 }, (_, index) => ({
    attempt_id: "earlier-attempt", connection_generation: "earlier-connection", session_id: "root",
    method: "elicitation/create", rpc_key: String(index).padStart(64, "0"), rpc_id: `form-${index}`,
    local_choice: "unsupported", protocol_action: "cancel", delivery: "drained",
    reason: index === 299 ? "attempt_ended" : "unsupported_schema",
  })) };
  const detailRef = `${base}/messages/1`;
  await mockChatHttp(page, (url) => url.pathname.startsWith("/api/"), async (route) => {
    const request = route.request();
    const { pathname, search } = new URL(request.url());
    let body: unknown;
    if (pathname === "/api/auth/login" && request.method() === "POST") body = { token };
    else if (request.method() !== "GET") return route.fallback();
    else if (pathname === "/api/auth/state") body = { accounts_exist: true };
    else if (pathname === "/api/auth/identity") body = { user_id: "form-user", label: "Reader", is_admin: false };
    else if (pathname === "/api/agents") body = [{ id: session.agent_id, name: "Octo", backend: session.backend, pinned: true, is_system: true }];
    else if (pathname === "/api/backends") body = { ...antigravityCatalogFixture(), available: [session.backend], default: session.backend };
    else if (pathname === `/api/backends/${session.backend}/models`) body = { model_options: [] };
    else if (pathname === "/api/sessions") body = [session];
    else if (isEmptyChatCollection(pathname, [session.id])) body = [];
    else if (pathname === `${base}/submissions`) body = { items: [], next_cursor: null };
    else if (pathname === detailRef && search === "?view=browser") body = { ...result, tool_input: { native_response_evidence: evidence } };
    else if (pathname === base) body = { ...session, next_message_seq: 3, oldest_loaded_seq: 1, has_more_messages: false,
      pending_questions: [question], subagents: [], active_attempt: { request_id: "request", attempt_id: "attempt" },
      dispatch_state: { generation: "service", revision: 1, paused: false, active_request_id: "request", active_operation: "message", items: [] },
      messages: [{ ...result, body_state: "preview", detail_ref: detailRef, tool_input: { form_replies_deferred: true } },
        { role: "assistant", type: "question_request", seq: 2, tool_use_id: question.question_id, tool_input: question }],
    };
    return body === undefined ? route.fallback() : route.fulfill({ json: body });
  });
  const sent: Record<string, unknown>[] = [];
  await page.routeWebSocket(`**/ws?token=${token}`, (socket) => {
    socket.onMessage((raw) => {
      const command = JSON.parse(String(raw));
      expect(command.type).toBe("answer_question");
      sent.push(command);
      socket.send(JSON.stringify({ type: "command_receipt", session_id: session.id, operation: command.type,
        client_command_id: command.client_command_id, accepted: true }));
      socket.send(JSON.stringify({ type: "question_answer", session_id: session.id, seq: 3,
        question_id: question.question_id, content: "First\nsecond updated", tool_input: { question_resolution: {
          version: 1, question_id: question.question_id, request_id: question.request_id, attempt_id: question.attempt_id,
          disposition: "answered", source: { kind: "account" }, client_command_id: command.client_command_id,
          form_answer: command.answers,
        } } }));
    });
  });
  await page.goto("/");
  await enterAccountCredentials(page, { username: "reader", password: "mock-password" });
  await page.locator(".agent-item", { hasText: "Octo" }).click();
  await page.locator(".session-item", { hasText: session.name }).click();
  await expect(page.getByText("Review details", { exact: true })).toBeVisible();
  await expect(page.getByText("Draft context Visible to the reviewer.", { exact: true })).toBeVisible();
  const note = page.getByRole("textbox", { name: "Notes" });
  await expect(note).toHaveValue("First\nsecond");
  await note.fill("First\nsecond updated");
  const decision = page.getByRole("combobox", { name: "Decision" });
  await expect(decision).toHaveValue("");
  await expect(decision.getByRole("option", { name: "Choose…", exact: true })).toHaveCount(1);
  await decision.selectOption({ label: "Choose…" });
  const count = page.getByRole("textbox", { name: "Count" });
  const ratio = page.getByRole("textbox", { name: "Ratio" });
  const submit = page.getByRole("button", { name: "Submit", exact: true });
  await ratio.fill("0.1");
  await count.fill("9007199254740990.5");
  await expect(count).toHaveValue("9007199254740990.5");
  await expect(submit).toBeDisabled();
  await count.fill("9.007199254740991e15");
  await expect(submit).toBeEnabled();
  await ratio.fill("1.00000000000000001");
  await expect(ratio).toHaveValue("1.00000000000000001");
  await expect(submit).toBeDisabled();
  await ratio.fill("+.100e0");
  await submit.click();
  await expect.poll(() => sent[0]?.answers).toEqual({
    kind: "acp_form", version: 1, action: "accept", content: {
      note: "First\nsecond updated", decision: "decision-value", count: Number.MAX_SAFE_INTEGER, ratio: 0.1,
    },
  });
  await expect(page.getByText("Done", { exact: true })).toBeVisible();
  await expect(page.getByRole("list", { name: "Antigravity form replies" })).toHaveCount(0);
  const detail = page.getByRole("button", { name: "View full message", exact: true });
  await detail.focus();
  await detail.press("Enter");
  const replies = page.getByRole("list", { name: "Antigravity form replies" });
  await expect(replies.getByRole("listitem")).toHaveCount(300);
  await expect(replies.getByRole("listitem").last()).toContainText("The execution ended before an answer could be sent.");
  await expect(replies.getByRole("listitem").last()).toContainText("Cancel was written to Antigravity.");
});
