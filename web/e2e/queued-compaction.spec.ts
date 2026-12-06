import { backendCatalogFixture } from "../src/test-support/backendCatalog";
import { enterAccountCredentials } from "./current-account";
import { isEmptyChatCollection, isMockSubmission, mockChatHttp, mockChatTest, routeMockChatSocket } from "./mock-chat";
import { expect, type Page, type WebSocketRoute } from "./test";

// ChatView.test.tsx covers the backend mapping. test_queued_compact.py covers
// Owner/SQLite/native-process ordering. This checks the claim race across tabs.
mockChatTest("codex queued compact follows server claim across tabs and refresh", async ({ page, context }) => {
  const token = "compact-browser-token";
  const session = { id: "queued-compact-browser", agent_id: "compact-agent", name: "Queued compaction",
    backend: "codex", status: "running", can_steer: true, can_compact: true, archived: false,
    working_dir: "/tmp", created_at: "2026-11-07T00:00:00Z" };
  const ordinary = { request_id: "ordinary", operation: "message" as const, source: "bg", summary: "Background return", priority: false };
  const compact = { request_id: "compact-original", operation: "compact" as const, source: "human", summary: "/compact", priority: false };
  let state = { generation: "compact-service", revision: 1, paused: false,
    active_request_id: "original-work", active_operation: "message" as "message" | "compact", items: [ordinary, compact] };
  const sockets = new Set<WebSocketRoute>();
  const requests: Record<string, unknown>[] = [];
  const openSession = async (tab: Page) => {
    await tab.locator(".agent-item", { hasText: "Octo" }).click();
    await tab.locator(".session-item", { hasText: session.name }).click();
    await expect(tab.locator(".conn-status.on")).toBeVisible();
  };
  const openTab = async (tab: Page, login = false) => {
    await mockChatHttp(tab, (url) => url.pathname.startsWith("/api/"), async (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      let data: unknown;
      if (path === "/api/auth/login" && request.method() === "POST") data = { token };
      else if (request.method() !== "GET") return route.fallback();
      else if (path === "/api/auth/state") data = { accounts_exist: true };
      else if (path === "/api/auth/identity") data = { user_id: "compact-user", label: "Operator", is_admin: true };
      else if (path === "/api/agents") data = [{ id: session.agent_id, name: "Octo", backend: session.backend, is_system: true, pinned: true, archived: false }];
      else if (path === "/api/backends") data = backendCatalogFixture([session.backend], session.backend);
      else if (path === "/api/sessions") data = [session];
      else if (path === `/api/sessions/${session.id}/submissions`) data = { items: [], next_cursor: null };
      else if (path === `/api/sessions/${session.id}`) data = { ...session, messages: [], next_message_seq: 0,
        oldest_loaded_seq: null, has_more_messages: false, pending_questions: [], subagents: [],
        active_attempt: { request_id: state.active_request_id, attempt_id: "attempt-" + state.active_request_id },
        dispatch_state: state, context_generation: state.generation, context_state: null };
      else if (isEmptyChatCollection(path, [session.id])) data = [];
      return data === undefined ? route.fallback() : route.fulfill({ json: data });
    });
    await routeMockChatSocket(tab, token, (socket) => {
      sockets.add(socket);
      socket.onClose(() => { sockets.delete(socket); });
    }, (command, socket) => {
      if (command.type === "cancel_compact") {
        expect(command).toMatchObject({
          session_id: session.id, request_id: compact.request_id, generation: state.generation,
          client_command_id: expect.any(String),
        });
        state = { ...state, revision: 2, active_request_id: compact.request_id, active_operation: "compact", items: [ordinary] };
        for (const client of sockets) {
          client.send(JSON.stringify({ type: "dispatch_state", session_id: session.id, dispatch_state: state }));
        }
        socket.send(JSON.stringify({ type: "command_receipt", session_id: session.id,
          operation: "cancel_compact", client_command_id: command.client_command_id, accepted: false,
          code: "already_started", message: "Compaction already started. Use Stop to interrupt it." }));
      } else if (isMockSubmission(command, session)) {
        socket.send(JSON.stringify({ type: "submission", session_id: session.id,
          client_request_id: command.client_request_id, accepted: true, request_id: "queued-human" }));
      } else return false;
      requests.push(command);
      return true;
    });
    await tab.goto("/");
    if (login) await enterAccountCredentials(tab, { username: "operator", password: "mock-password" });
    await openSession(tab);
  };
  const queue = (tab: Page) => tab.getByLabel("Queued messages");
  const cancel = (tab: Page) => tab.getByRole("button", { name: "Cancel pending compaction" });
  const send = (tab: Page) => tab.getByRole("button", { name: "Queue message", exact: true });

  await openTab(page, true);
  const observer = await context.newPage();
  try {
    await openTab(observer);
    for (const tab of [page, observer]) {
      await expect(queue(tab).locator(".queue-content")).toHaveText(["Background return", "/compact"]);
      await expect(queue(tab).getByText("Waiting to compact after current work")).toBeVisible();
      await expect(send(tab)).toBeVisible();
    }
    await cancel(page).click();
    await expect(page.getByLabel("Command confirmations").getByRole("alert")).toContainText("Compaction already started. Use Stop");
    for (const tab of [page, observer]) {
      await expect(queue(tab).getByText("Compacting native context…")).toBeVisible();
      await expect(queue(tab).locator(".queue-content")).toHaveText(["Background return"]);
      await expect(cancel(tab)).toHaveCount(0);
    }
    await observer.reload();
    await openSession(observer);
    await expect(queue(observer).getByText("Compacting native context…")).toBeVisible();
    await expect(queue(observer).locator(".queue-content")).toHaveText(["Background return"]);
    await expect(cancel(observer)).toHaveCount(0);
    await observer.locator(".chat-input-bar textarea").fill("Continue after compact");
    await send(observer).click();
    await expect.poll(() => requests.map((command) => command.type)).toEqual(["cancel_compact", "send_message"]);
    expect(requests[1].content).toBe("Continue after compact");
  } finally {
    await observer.close();
  }
});
