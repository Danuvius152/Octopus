import type { Route } from "@playwright/test";
import { browserTest, expect, type Page, type WebSocketRoute } from "./test";
import { OFFLINE_VITE_HMR_PATH } from "./vite-hmr";

export const mockChatTest = browserTest.extend<{ _mockTraffic: void }>({
  _mockTraffic: [async ({ context, baseURL, _offlineNetwork }, use) => {
    void _offlineNetwork;
    if (process.env.OCTOPUS_E2E_MODE !== "offline" || !baseURL) throw new Error("Mock chat requires offline E2E");
    const devServer = new URL(baseURL);
    await context.route((url) => url.pathname === "/api" || url.pathname.startsWith("/api/"), async (route) => {
      const request = route.request();
      const path = new URL(request.url()).pathname;
      expect.soft(false, `Unexpected mock HTTP request: ${request.method()} ${path}`).toBe(true);
      await route.abort("blockedbyclient");
    });
    await context.routeWebSocket((url) => url.origin !== socketOrigin(devServer) || url.pathname !== OFFLINE_VITE_HMR_PATH, async (socket) => {
      expect.soft(false, `Unexpected mock WebSocket: ${new URL(socket.url()).pathname}`).toBe(true);
      await socket.close({ code: 1008 });
    });
    await use();
  }, { auto: true }],
});

function mockOrigin() {
  const { baseURL } = mockChatTest.info().project.use;
  if (!baseURL) throw new Error("Mock chat requires a project baseURL");
  return new URL(baseURL);
}

function socketOrigin(url: URL) {
  return url.origin.replace(/^http/, "ws");
}

export function mockChatHttp(page: Page, matches: (url: URL) => boolean, handler: (route: Route) => Promise<void>) {
  const { origin } = mockOrigin();
  return page.route((url) => url.origin === origin && matches(url), handler);
}

export function mockChatGet(page: Page, path: string, handler: (route: Route) => Promise<void>) {
  return mockChatHttp(page, (url) => url.pathname + url.search === path, (route) =>
    route.request().method() === "GET" ? handler(route) : route.fallback());
}

export function isEmptyChatCollection(path: string, sessionIds: readonly string[]): boolean {
  return ["/api/applications", "/api/connectors", "/api/credentials", "/api/schedules"].includes(path) ||
    sessionIds.some((id) => ["bg-task-summaries", "delegations", "research", "wiki-jobs"]
      .some((collection) => path === `/api/sessions/${id}/${collection}`));
}

export interface MockSubmission { content: string; client_request_id: string }

type MockSubmissionSession = { id: string; backend: string };

export function isMockSubmission(
  message: Record<string, unknown>, session: MockSubmissionSession,
): message is Record<string, unknown> & MockSubmission {
  const requestId = message.client_request_id;
  return message.type === "send_message" && message.session_id === session.id &&
    message.expected_backend === session.backend && typeof message.content === "string" &&
    typeof requestId === "string" && requestId.length > 0 && requestId.length <= 128;
}

export function routeMockChatSocket(
  page: Page, token: string, connected: (socket: WebSocketRoute) => void,
  receive?: (message: Record<string, unknown>, socket: WebSocketRoute) => boolean,
) {
  const origin = socketOrigin(mockOrigin());
  return page.routeWebSocket((url) => url.origin === origin && url.pathname === "/ws" &&
    url.search === `?token=${encodeURIComponent(token)}`, (socket) => {
    socket.onMessage(async (payload) => {
      let parsed: unknown;
      try {
        if (typeof payload === "string") parsed = JSON.parse(payload);
      } catch { /* Invalid payloads fail below. */ }
      const message = parsed && typeof parsed === "object" && !Array.isArray(parsed)
        ? parsed as Record<string, unknown> : null;
      if (message && receive?.(message, socket)) return;
      const operation = typeof message?.type === "string" ? message.type : "<invalid>";
      expect.soft(false, `Unexpected mock WebSocket message: ${operation}`).toBe(true);
      await socket.close({ code: 1008 });
    });
    connected(socket);
  });
}

export function mockChatSocket(
  page: Page, token: string, connected: (socket: WebSocketRoute) => void,
  submit?: { session: MockSubmissionSession; receive: (message: MockSubmission) => void },
) {
  return routeMockChatSocket(page, token, connected, (message) => {
    if (!submit || !isMockSubmission(message, submit.session)) return false;
    submit.receive({ content: message.content, client_request_id: message.client_request_id });
    return true;
  });
}
