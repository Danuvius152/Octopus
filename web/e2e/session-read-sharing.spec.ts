import { isEmptyChatCollection, mockChatHttp, mockChatSocket, mockChatTest as test } from "./mock-chat";
import { backendCatalogFixture } from "../src/test-support/backendCatalog";
import events from "../src/lib/wsProducerFixtures.json" with { type: "json" };
import { enterAccountCredentials } from "./current-account";
import { expect, type WebSocketRoute } from "./test";

test("returning to a session shares its pending detail, BG and delegation GETs", async ({ page }) => {
  const agent = { ...events.agent_updated.agent, id: "navigation-agent", backend: "codex" };
  const sessions = ["a", "b"].map((id) => ({ id, agent_id: agent.id, name: `Session ${id.toUpperCase()}`,
    backend: "codex", status: "idle", archived: false, working_dir: "/tmp", created_at: "2026-11-02T00:00:00Z" }));
  const suffixes = ["", "/bg-task-summaries", "/delegations"];
  const counts = new Map<string, number>();
  const sessionReads = (id: string) => suffixes.map((suffix) => counts.get(`/api/sessions/${id}${suffix}`) ?? 0);
  let releaseA!: () => void;
  const holdA = new Promise<void>((resolve) => { releaseA = resolve; });
  const retiredRequests: string[] = [];
  page.on("request", (request) => {
    if (/\/api\/sessions\/[^/]+\/research(?:\/|$)/.test(new URL(request.url()).pathname)) retiredRequests.push(request.url());
  });
  await mockChatHttp(page, (url) => url.pathname.startsWith("/api/"), async (route) => {
    const path = new URL(route.request().url()).pathname;
    const method = route.request().method();
    let data: unknown;
    if (method === "POST" && path === "/api/auth/login") data = { token: "navigation-token" };
    else if (method !== "GET") return route.fallback();
    else if (path === "/api/auth/state") data = { accounts_exist: true };
    else if (path === "/api/auth/identity") data = { user_id: "navigation-user", label: "Reader", is_admin: false };
    else if (path === "/api/agents") data = [agent];
    else if (path === "/api/backends") data = backendCatalogFixture(["codex"], "codex");
    else if (path === "/api/sessions") data = sessions;
    else {
      const session = sessions.find(({ id }) => suffixes.some((suffix) => path === `/api/sessions/${id}${suffix}`));
      if (session) {
        counts.set(path, (counts.get(path) ?? 0) + 1);
        if (session.id === "a") await holdA;
        if (path === `/api/sessions/${session.id}`) data = { ...session,
          messages: [{ role: "assistant", type: "text", seq: 0, content: `${session.name} saved history` }],
          next_message_seq: 1, oldest_loaded_seq: 0, has_more_messages: false, active_attempt: null,
          dispatch_state: { generation: "navigation-service", revision: 1, paused: false,
            active_request_id: null, active_operation: null, items: [] },
        };
        if (isEmptyChatCollection(path, [session.id])) data = [];
      }
    }
    if (sessions.some(({ id }) => path === `/api/sessions/${id}/submissions`)) data = { items: [], next_cursor: null };
    if (data === undefined && isEmptyChatCollection(path, sessions.map(({ id }) => id))) data = [];
    return data === undefined ? route.fallback() : route.fulfill({ json: data });
  });
  const sockets: WebSocketRoute[] = [];
  await mockChatSocket(page, "navigation-token", (socket) => { sockets.push(socket); });
  const lateFrames = async (phase: string) => {
    const socket = sockets[sockets.length - 1];
    const original = { session_id: "a", research_id: "old-job" };
    socket.send(JSON.stringify({ ...original, type: "research_started", question: "Retired report question" }));
    socket.send(JSON.stringify({ ...original, type: "research_failed", status: "interrupted", error: "Original worker retired" }));
    // The active connection must process a subsequent ordinary frame.
    const name = `Octo ${phase}`;
    socket.send(JSON.stringify({ ...events.agent_updated, agent_id: agent.id, agent: { ...agent, name } }));
    await expect(page.locator(".agent-item", { hasText: name })).toBeVisible();
    await expect(page.getByText(/Retired report question|Original worker retired/)).toHaveCount(0);
    await expect(transcriptHistory()).toBeVisible();
    expect(retiredRequests).toEqual([]);
  };
  const transcriptHistory = () => page.locator(".chat-messages").getByText("Session A saved history");
  try {
    await page.goto("/");
    await enterAccountCredentials(page, { username: "reader", password: "mock-password" });
    await page.locator(".agent-item", { hasText: agent.name }).click();
    const entry = (id: string) => page.locator(`.session-item[data-session-id="${id}"]`);
    const transcript = page.locator(".chat-messages");

    // Establish the connection's generation before measuring compatible reads.
    const warmReads = Promise.all(suffixes.map(async (suffix) => {
      const response = await page.waitForResponse((response) => new URL(response.url()).pathname === `/api/sessions/b${suffix}`);
      await response.finished();
    }));
    await entry("b").click();
    await expect(transcript.getByText("Session B saved history")).toBeVisible();
    await warmReads;
    counts.clear();
    await entry("a").click();
    await expect.poll(() => sessionReads("a")).toEqual([1, 1, 1]);
    await entry("b").click();
    await expect(transcript.getByText("Session B saved history")).toBeVisible();
    await expect.poll(() => sessionReads("b")).toEqual([1, 1, 1]);
    await entry("a").click();
    await expect(entry("a")).toHaveClass(/\bactive\b/);

    releaseA();
    await expect(transcript.getByText("Session A saved history")).toBeVisible();
    expect(retiredRequests).toEqual([]);
    expect(sessionReads("a")).toEqual([1, 1, 1]);
    const connected = sockets.length;
    await sockets[connected - 1].close({ code: 1012, reason: "Reconnect" });
    await expect.poll(() => sockets.length).toBeGreaterThan(connected);
    await lateFrames("reconnected");
    const reconnected = sockets.length;
    await page.reload();
    await expect.poll(() => sockets.length).toBeGreaterThan(reconnected);
    await page.locator(".agent-item", { hasText: agent.name }).click();
    await entry("a").click();
    await expect(transcriptHistory()).toBeVisible();
    await lateFrames("refreshed");
  } finally {
    releaseA();
  }
});
