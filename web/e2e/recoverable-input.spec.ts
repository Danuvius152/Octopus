import { isEmptyChatCollection, isMockSubmission, mockChatHttp, mockChatTest as test, routeMockChatSocket } from "./mock-chat";
import { backendCatalogFixture } from "../src/test-support/backendCatalog";
import { deferred } from "../src/test-support/deferred";
import { expect, type Page } from "./test";
import { enterAccountCredentials } from "./current-account";

const session = { id: "recovery-browser", agent_id: "recovery-agent", name: "Recovery conversation", backend: "codex",
  working_dir: "/tmp", created_at: "2026-10-20T00:00:00Z", archived: false, status: "idle" };
const execution = { state: "withdrawn", state_version: 2, delivery_state: "none", execution_owner_request_id: "old-request", recoverable_input: true,
  reason_code: "service_restart_before_start" };

async function serveConversation(page: Page, conversation: typeof session) {
  await mockChatHttp(page, (url) => url.pathname.startsWith("/api/"), async (route) => {
    const { pathname: path } = new URL(route.request().url());
    const method = route.request().method();
    let data: unknown;
    if (method === "POST" && path === "/api/auth/login") data = { token: "browser-token" };
    else if (method !== "GET") return route.fallback();
    else if (path === "/api/auth/state") data = { accounts_exist: true };
    else if (path === "/api/auth/identity") data = { user_id: "browser-user", label: "Operator", is_admin: false };
    else if (path === "/api/agents") data = [{ id: session.agent_id, name: "Octo", backend: "codex", pinned: true, is_system: true }];
    else if (path === "/api/backends") data = backendCatalogFixture(["codex"], "codex");
    else if (path === "/api/sessions") data = [conversation];
    else if (path === `/api/sessions/${session.id}`) data = { ...conversation, messages: [], pending_questions: [], subagents: [],
      next_message_seq: 0, has_more_messages: false, dispatch_state: { generation: "restarted-service", revision: 0, paused: false, active_request_id: null, active_operation: null, items: [] } };
    else if (isEmptyChatCollection(path, [session.id])) data = [];
    return data === undefined ? route.fallback() : route.fulfill({ json: data });
  });
  return async () => {
    await page.locator(".agent-item", { hasText: "Octo" }).click();
    await page.locator(".session-item", { hasText: session.name }).click();
  };
}

/** Browser recovery contract; real SQLite reopen is covered in backend tests. */
test("saved input survives a page reload and only executes after an explicit new send", async ({ page }) => {
  const summary = { client_request_id: "原号/%2F+?/recovery", request_id: "old-request", operation: "message", execution, preview: "Saved input after restart", attachment_count: 0 };
  const editedInput = "Reviewed and edited before sending";
  const frames: Record<string, unknown>[] = [];
  const select = await serveConversation(page, session);
  await mockChatHttp(page, url => url.pathname.startsWith(`/api/sessions/${session.id}/submission`), async route => {
    const { pathname, searchParams } = new URL(route.request().url());
    if (route.request().method() !== "GET") return route.fallback();
    if (pathname.endsWith("/submissions")) return route.fulfill({ json: { items: frames.length ? [] : [summary], next_cursor: null } });
    if (!pathname.endsWith("/submission") || searchParams.get("client_id") !== summary.client_request_id) return route.fallback();
    await route.fulfill({ json: { session_id: session.id, ...summary, accepted: true,
      input: { kind: "message", content: "Saved input after restart 中文", attachment_ids: [], attachments: [], wiki_mode: null } } });
  });
  await routeMockChatSocket(page, "browser-token", () => {}, (data, socket) => {
    if (frames.length || !isMockSubmission(data, session) || data.content !== editedInput ||
        data.recovery_of_client_id !== summary.client_request_id || data.client_request_id === summary.client_request_id) return false;
    const clientId = data.client_request_id;
    frames.push(data);
    socket.send(JSON.stringify({ type: "submission", session_id: session.id, client_request_id: clientId,
      request_id: "new-request", operation: "message", accepted: true, execution: { state: "pending", state_version: 1,
        delivery_state: "none", execution_owner_request_id: "new-request", recoverable_input: false } }));
    socket.send(JSON.stringify({ type: "user_message", role: "user", session_id: session.id, content: editedInput,
      seq: 1, request_id: "new-request" }));
    return true;
  });
  const open = async () => {
    await select();
    await expect(page.getByText("Not executed · input saved")).toBeVisible();
  };
  await page.clock.install();
  await page.goto("/");
  await enterAccountCredentials(page, { username: "reader", password: "mock-password" });
  await open();
  await page.reload();
  await open();
  expect(frames).toHaveLength(0);
  await page.getByRole("button", { name: "Review saved input" }).click();
  await expect(page.getByText("Saved input after restart 中文", { exact: true })).toBeVisible();
  expect(frames).toHaveLength(0);
  await page.getByRole("button", { name: "Restore to input" }).click();
  const input = page.locator(".chat-input-bar textarea");
  await expect(input).toHaveValue("Saved input after restart 中文");
  expect(frames).toHaveLength(0);
  await input.fill(editedInput);
  await expect(page.getByRole("button", { name: "Restore to input" })).toBeDisabled();
  await page.getByRole("button", { name: "Send message", exact: true }).click();
  await expect.poll(() => frames.length).toBe(1);
  expect(frames[0]).toMatchObject({ content: editedInput, recovery_of_client_id: summary.client_request_id });
  expect(frames[0].client_request_id).not.toBe(summary.client_request_id);
  await expect(page.getByText(editedInput, { exact: true })).toBeVisible();
  await page.clock.fastForward(30_001);
  await expect(page.getByRole("button", { name: "Retry admission confirmation" })).toHaveCount(0);
  expect(frames).toHaveLength(1);
});

for (const text of ["Review both files", ""]) {
  test(`withdrawn ${text ? "text and files" : "files only"} opening requires all files after two reloads`, async ({ page }) => {
    const source = { session_id: "source", revision: "a".repeat(64) };
    const conversation = { ...session, handoff_source: source };
    const open = await serveConversation(page, conversation);
    const frames: Record<string, unknown>[] = [];
    const base = `/api/sessions/${session.id}`;
    let uploads = 0;
    await mockChatHttp(page, url => url.pathname.startsWith(base + "/"), async route => {
      const { pathname, searchParams } = new URL(route.request().url());
      if (route.request().method() === "POST" && pathname === base + "/attachments") {
        const id = ++uploads;
        return route.fulfill({ json: { id: `upload-${id}`, filename: `file-${id}.txt`, size: 5, mime_type: "text/plain" } });
      }
      if (route.request().method() !== "GET") return route.fallback();
      if (pathname === base + "/submissions") return route.fulfill({ json: { items: [], next_cursor: null } });
      if (pathname === base + "/submission" && frames.length === 1 && searchParams.get("client_id") === frames[0].client_request_id) {
        return route.fulfill({ json: { session_id: session.id, client_request_id: frames[0].client_request_id,
          request_id: "old-request", operation: "message", accepted: true, execution } });
      }
      return route.fallback();
    });
    await routeMockChatSocket(page, "browser-token", () => {}, (data, socket) => {
      if (!isMockSubmission(data, session) || frames.length >= 2) return false;
      frames.push(data);
      if (frames.length === 2) socket.send(JSON.stringify({ type: "submission", session_id: session.id,
        client_request_id: data.client_request_id, request_id: "retry", operation: "message", accepted: true,
        execution: { state: "pending", state_version: 1, delivery_state: "none", execution_owner_request_id: "retry", recoverable_input: false } }));
      return true;
    });
    await page.goto("/");
    await enterAccountCredentials(page, { username: "reader", password: "mock-password" });
    await open();
    const input = page.locator(".chat-input-bar textarea");
    const send = page.getByRole("button", { name: "Send message", exact: true });
    const attach = (id: number) => page.getByTestId("attachment-file-input").setInputFiles({
      name: `file-${id}.txt`, mimeType: "text/plain", buffer: Buffer.from("proof"),
    });
    await input.fill(text);
    await attach(1);
    await attach(2);
    await send.click();
    await expect.poll(() => frames.length).toBe(1);
    expect(frames[0]).toMatchObject({ handoff_source: source, content: text, attachment_ids: ["upload-1", "upload-2"] });
    await page.reload();
    await open();
    const check = page.getByRole("button", { name: "Retry admission confirmation" });
    await check.click();
    const missing = page.getByText(/Re-attach 2 files/);
    await expect(missing).toBeVisible();
    await input.fill("Edited");
    await input.fill(text);
    await page.reload();
    await open();
    await expect(check).toHaveCount(0);
    await expect(input).toHaveValue(text);
    await expect(missing).toBeVisible();
    await expect(send).toBeDisabled();
    await input.press("Enter");
    if (text) {
      const identity = deferred<void>();
      await mockChatHttp(page, url => url.pathname === "/api/auth/identity", async route => {
        await identity.promise;
        await route.fallback();
      });
      try {
        await page.reload();
        await open();
        await expect(page.getByRole("button", { name: "Retry draft check" })).toBeVisible();
        await input.fill("While waiting");
        await input.press("Enter");
        await input.fill(text);
        await attach(3);
        await expect(send).toBeDisabled();
        await expect(page.getByRole("button", { name: "Remove file-3.txt" })).toBeVisible();
        expect(uploads).toBe(2);
        expect(frames).toHaveLength(1);
      } finally {
        identity.resolve();
      }
      await expect(missing).toBeVisible();
      await expect(input).toHaveValue(text);
    } else await attach(3);
    await expect.poll(() => uploads).toBe(3);
    await expect(send).toBeDisabled();
    await input.press("Enter");
    await attach(4);
    await expect(send).toBeEnabled();
    expect(frames).toHaveLength(1);
    await send.click();
    await expect.poll(() => frames.length).toBe(2);
    expect(frames[1]).toMatchObject({ session_id: session.id, content: text, attachment_ids: ["upload-3", "upload-4"],
      recovery_of_client_id: frames[0].client_request_id });
    expect(frames[1].client_request_id).not.toBe(frames[0].client_request_id);
    await expect(check).toHaveCount(0);
    await expect(page.getByRole("button", { name: "Discard draft" })).toHaveCount(0);
    await expect(input).toHaveValue("");
  });
}
