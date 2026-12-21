import { isEmptyChatCollection, isMockSubmission, mockChatHttp, mockChatTest, routeMockChatSocket } from "./mock-chat";
import { backendCatalogFixture } from "../src/test-support/backendCatalog";
import { enterAccountCredentials } from "./current-account";
import { expect, type WebSocketRoute } from "./test";

/** Deterministic HTTP/WS boundary script. Queue execution is covered by the
 * real driver in test_session_dispatch.py; this checks the browser contract
 * without starting a CLI or model. */
mockChatTest("Stop keeps returns paused through correction and reconnect until explicit Resume", async ({ page }) => {
  const session = {
    id: "paused-dispatch-browser", agent_id: "dispatch-agent", name: "Dispatch conversation",
    backend: "codex", working_dir: "/tmp", created_at: "2026-10-13T00:00:00Z", archived: false,
  };
  const pending = [
    { request_id: "bg-return", operation: "message" as const, source: "bg", summary: "Background command finished", priority: false },
    { request_id: "agent-return", operation: "message" as const, source: "delegation", summary: "Child agent returned", priority: false },
  ];
  const snapshots = {
    initial: { generation: "browser-service", revision: 1, paused: false, active_request_id: "original",
      stop_target: { kind: "request", request_id: "original", attempt_id: "attempt-original", revision: 1 }, active_operation: "message" as const, items: pending },
    paused: { generation: "browser-service", revision: 2, paused: true, active_request_id: null, active_operation: null, items: pending },
    correcting: { generation: "browser-service", revision: 3, paused: true, active_request_id: "correction", active_operation: "message" as const, items: pending },
    corrected: { generation: "browser-service", revision: 4, paused: true, active_request_id: null, active_operation: null, items: pending },
    resumed: { generation: "browser-service", revision: 6, paused: false, active_request_id: "bg-return", active_operation: "message" as const, items: pending.slice(1) },
  };
  let phase: keyof typeof snapshots = "initial";
  let socket: WebSocketRoute;
  let connections = 0;
  let resumed = 0;
  const requests: Record<string, unknown>[] = [];
  const correctionText = "correct the direction";
  const interrupted = { kind: "outcome", operation: "message", request_id: "original", status: "interrupted", recovery: {} };
  const final = { kind: "outcome", operation: "message", request_id: "correction", status: "success", recovery: {} };
  const context = { request_context: { request_id: "correction", source: "human", work_id: null } };
  const messages = [
    { role: "system", type: "result", content: interrupted, is_error: true, seq: 0 },
    { role: "user", type: "text", content: correctionText, tool_input: context, seq: 1 },
    { role: "assistant", type: "text", content: "Direction corrected", seq: 2 },
    { role: "system", type: "result", content: final, is_error: false, seq: 3 },
  ];
  const send = (frame: Record<string, unknown>) => socket.send(JSON.stringify({ session_id: session.id, ...frame }));

  await mockChatHttp(page, (url) => url.pathname.startsWith("/api/"), async (route) => {
    const request = route.request();
    const { pathname: path, search } = new URL(request.url());
    const method = request.method();
    const resume = path === `/api/sessions/${session.id}/dispatch/resume`;
    let data: unknown;
    if (method === "POST" && path === "/api/auth/login") data = { token: "browser-token" };
    else if (resume) {
      if (method !== "POST" || search || request.headers().authorization !== "Bearer browser-token" || phase !== "corrected") {
        return route.fallback();
      }
      resumed += 1;
      phase = "resumed";
      // A newer live snapshot arrives before an older HTTP response.
      send({ type: "dispatch_state", dispatch_state: snapshots.resumed });
      send({ type: "status", status: "running" });
      data = { ...snapshots.resumed, revision: 5, items: pending };
    }
    else if (method !== "GET") return route.fallback();
    else if (path === "/api/auth/state") data = { accounts_exist: true };
    else if (path === "/api/auth/identity") data = { user_id: "browser-user", label: "Operator", is_admin: true };
    else if (path === "/api/agents") data = [{ id: session.agent_id, name: "Octo", backend: "codex", is_system: true, pinned: true, archived: false }];
    else if (path === "/api/backends") data = backendCatalogFixture(["codex"], "codex");
    else if (path === "/api/sessions") data = [{ ...session, status: phase === "initial" || phase === "correcting" || phase === "resumed" ? "running" : "idle" }];
    else if (path === `/api/sessions/${session.id}`) data = {
      ...session, status: phase === "initial" || phase === "correcting" || phase === "resumed" ? "running" : "idle",
      messages: phase === "corrected" || phase === "resumed" ? messages : [],
      next_message_seq: phase === "corrected" || phase === "resumed" ? 4 : 0,
      oldest_loaded_seq: 0, has_more_messages: false, pending_questions: [], subagents: [],
      active_attempt: snapshots[phase].active_request_id === null ? null : {
        request_id: snapshots[phase].active_request_id, attempt_id: `attempt-${snapshots[phase].active_request_id}`,
      },
      dispatch_state: snapshots[phase],
    };
    else if (path === `/api/sessions/${session.id}/submissions`) data = { items: [], next_cursor: null };
    else if (isEmptyChatCollection(path, [session.id])) data = [];
    return data === undefined ? route.fallback() : route.fulfill({ json: data });
  });
  await routeMockChatSocket(page, "browser-token", (ws) => {
    socket = ws;
    connections += 1;
  }, (request) => {
    if (phase === "initial" && request.type === "interrupt") {
      const commandId = request.client_command_id;
      if (request.session_id !== session.id || typeof commandId !== "string" || !commandId || commandId.length > 128 ||
          request.request_id !== snapshots.initial.active_request_id || request.attempt_id !== "attempt-original" ||
          request.generation !== snapshots.initial.generation || request.revision !== snapshots.initial.revision) return false;
      phase = "paused";
      send({ type: "dispatch_state", dispatch_state: snapshots.paused });
      send({ type: "result", seq: 0, content: interrupted, is_error: true });
      send({ type: "status", status: "idle" });
    } else if (phase === "paused" && isMockSubmission(request, session) && request.content === correctionText) {
      phase = "correcting";
      send({ type: "user_message", seq: 1, content: correctionText, tool_input: context });
      send({ type: "dispatch_state", dispatch_state: snapshots.correcting });
      send({ type: "status", status: "running" });
    } else return false;
    requests.push(request);
    return true;
  });

  await page.goto("/");
  await enterAccountCredentials(page, { username: "reader", password: "mock-password" });
  await page.locator(".agent-item", { hasText: "Octo" }).click();
  await page.locator(".session-item", { hasText: session.name }).click();
  await expect(page.locator(".queue-content")).toHaveText(["Background command finished", "Child agent returned"]);
  await page.getByRole("button", { name: "Stop", exact: true }).click();
  await expect(page.getByText("Paused · 2 pending")).toBeVisible();
  expect(resumed).toBe(0);
  await page.locator(".chat-input-bar textarea").fill(correctionText);
  await page.getByRole("button", { name: "Send message", exact: true }).click();
  await expect(page.locator(".status-badge")).toHaveText("running");
  await expect(page.getByText("Paused · 2 pending")).toBeVisible();
  await expect(page.locator(".dispatch-pause-hint")).toContainText("takes priority");
  phase = "corrected";
  send({ type: "assistant_text", seq: 2, content: "Direction corrected" });
  send({ type: "result", seq: 3, content: final, is_error: false });
  send({ type: "dispatch_state", dispatch_state: snapshots.corrected });
  send({ type: "status", status: "idle" });
  await expect(page.locator(".status-badge")).toHaveText("idle");
  socket!.close({ code: 1012, reason: "Reconnect regression" });
  await expect.poll(() => connections).toBe(2);
  await expect(page.locator(".conn-status.on")).toBeVisible();
  await expect(page.getByText("Paused · 2 pending")).toBeVisible();
  await expect(page.locator(".queue-content")).toHaveText(["Background command finished", "Child agent returned"]);
  expect(resumed).toBe(0);
  await page.getByRole("button", { name: "Resume processing" }).click();
  await expect(page.locator(".queue-list-label")).toContainText("Queued (1)");
  await expect(page.locator(".queue-content")).toHaveText(["Child agent returned"]);
  expect(resumed).toBe(1);
  expect(requests.map((request) => request.type)).toEqual(["interrupt", "send_message"]);
});
