import { isEmptyChatCollection, isMockSubmission, mockChatHttp, mockChatTest as test, routeMockChatSocket } from "./mock-chat";
import { backendCatalogFixture } from "../src/test-support/backendCatalog";
import { expect } from "./test";
import { enterAccountCredentials } from "./current-account";

/** Browser recovery contract; real SQLite reopen is covered in backend tests. */
test("saved input survives a page reload and only executes after an explicit new send", async ({ page }) => {
  const session = { id: "recovery-browser", agent_id: "recovery-agent", name: "Recovery conversation", backend: "codex",
    working_dir: "/tmp", created_at: "2026-10-20T00:00:00Z", archived: false, status: "idle" };
  const execution = { state: "withdrawn", state_version: 2, delivery_state: "none", execution_owner_request_id: "old-request", recoverable_input: true,
    reason_code: "service_restart_before_start" };
  const summary = { client_request_id: "原号/%2F+?/recovery", request_id: "old-request", operation: "message", execution, preview: "Saved input after restart", attachment_count: 0 };
  const editedInput = "Reviewed and edited before sending";
  const frames: Record<string, unknown>[] = [];
  await mockChatHttp(page, (url) => url.pathname.startsWith("/api/"), async (route) => {
    const { pathname: path, searchParams } = new URL(route.request().url());
    const method = route.request().method();
    let data: unknown;
    if (method === "POST" && path === "/api/auth/login") data = { token: "browser-token" };
    else if (method !== "GET") return route.fallback();
    else if (path === "/api/auth/state") data = { accounts_exist: true };
    else if (path === "/api/auth/identity") data = { user_id: "browser-user", label: "Operator", is_admin: false };
    else if (path === "/api/agents") data = [{ id: session.agent_id, name: "Octo", backend: "codex", pinned: true, is_system: true }];
    else if (path === "/api/backends") data = backendCatalogFixture(["codex"], "codex");
    else if (path === "/api/sessions") data = [session];
    else if (path === `/api/sessions/${session.id}`) data = { ...session, messages: [], pending_questions: [], subagents: [],
      next_message_seq: 0, has_more_messages: false, dispatch_state: { generation: "restarted-service", revision: 0, paused: false, active_request_id: null, active_operation: null, items: [] } };
    else if (path === `/api/sessions/${session.id}/submissions`) data = { items: frames.length ? [] : [summary], next_cursor: null };
    else if (path === `/api/sessions/${session.id}/submission` && searchParams.get("client_id") === summary.client_request_id) data = { session_id: session.id, ...summary, accepted: true,
      input: { kind: "message", content: "Saved input after restart 中文", attachment_ids: [], attachments: [], wiki_mode: null } };
    else if (isEmptyChatCollection(path, [session.id])) data = [];
    return data === undefined ? route.fallback() : route.fulfill({ json: data });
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
    await page.locator(".agent-item", { hasText: "Octo" }).click();
    await page.locator(".session-item", { hasText: session.name }).click();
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
