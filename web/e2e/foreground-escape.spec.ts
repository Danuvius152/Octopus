import { isEmptyChatCollection, mockChatHttp, mockChatTest as test, routeMockChatSocket } from "./mock-chat";
import { backendCatalogFixture } from "../src/test-support/backendCatalog";
import { enterAccountCredentials } from "./current-account";
import { expect } from "./test";

for (const action of ["button", "Escape"]) {
  test(`refreshed Claude host stops by ${action} without changing send eligibility`, async ({ page }) => {
    const session = { id: "held-session", agent_id: "held-agent", name: "Claude host", backend: "claude-code",
      working_dir: "/tmp", created_at: "2026-11-14T00:00:00Z", status: "idle", archived: false };
    const stop_target = { kind: "claude_host", request_id: "finished", attempt_id: "original", revision: 4 };
    const dispatch = { generation: "held-service", revision: 6, paused: false, input_action: "send",
      active_request_id: null, active_operation: null, items: [] };
    const commands: Record<string, unknown>[] = [];
    await mockChatHttp(page, url => url.pathname.startsWith("/api/"), async route => {
      const path = new URL(route.request().url()).pathname;
      let data: unknown;
      if (path === "/api/auth/login") data = { token: "held-token" };
      else if (route.request().method() !== "GET") return route.fallback();
      else if (path === "/api/auth/state") data = { accounts_exist: true };
      else if (path === "/api/auth/identity") data = { user_id: "held-user", label: "Owner", is_admin: true };
      else if (path === "/api/agents") data = [{ id: session.agent_id, name: "Octo", backend: session.backend, is_system: true, pinned: true, archived: false }];
      else if (path === "/api/backends") data = backendCatalogFixture(["claude-code"], "claude-code");
      else if (path === "/api/sessions") data = [session];
      else if (path === `/api/sessions/${session.id}`) data = { ...session, messages: [], next_message_seq: 0,
        oldest_loaded_seq: 0, has_more_messages: false, pending_questions: [], active_attempt: null,
        subagents: Array.from({ length: 5 }, (_, i) => ({ task_id: String(i), tool_use_id: `tool-${i}`,
          status: i ? "running" : "completed" })), dispatch_state: { ...dispatch, stop_target } };
      else if (path === `/api/sessions/${session.id}/submissions`) data = { items: [], next_cursor: null };
      else if (isEmptyChatCollection(path, [session.id])) data = [];
      return data === undefined ? route.fallback() : route.fulfill({ json: data });
    });
    let publish: (status: string, revision: number) => void;
    await routeMockChatSocket(page, "held-token", socket => {
      publish = (stop_status, revision) => socket.send(JSON.stringify({ type: "dispatch_state", session_id: session.id,
        dispatch_state: { ...dispatch, paused: true, input_action: "paused", revision, stop_status } }));
    }, (command, socket) => {
      if (command.type !== "interrupt" || commands.length) return false;
      commands.push(command);
      socket.send(JSON.stringify({ type: "command_receipt", session_id: session.id, operation: "interrupt",
        client_command_id: command.client_command_id, accepted: true }));
      publish("stopping", 7);
      return true;
    });
    await page.goto("/");
    await enterAccountCredentials(page, { username: "reader", password: "mock-password" });
    const openSession = async () => {
      await page.locator(".agent-item", { hasText: "Octo" }).click();
      await page.locator(".session-item", { hasText: session.name }).click();
      await expect(page.locator(".conn-status.on")).toBeVisible();
    };
    await openSession();
    const stop = page.getByRole("button", { name: "Stop", exact: true });
    await expect(stop).toBeVisible();
    await page.reload();
    await openSession();
    await expect(page.getByText(/ends remaining Claude work/)).toBeVisible();
    await expect(page.getByRole("button", { name: "Send message", exact: true })).toBeVisible();
    if (action === "button") await stop.click();
    else await page.keyboard.press("Escape");
    await expect(page.getByText("Stopping remaining Claude work…")).toBeVisible();
    await expect(stop).toHaveCount(0);
    await page.keyboard.press("Escape");
    publish!("unconfirmed", 8);
    await expect(page.getByText(/Claude host exit is unconfirmed/)).toBeVisible();
    expect(commands).toMatchObject([{ type: "interrupt", session_id: session.id, generation: dispatch.generation,
      request_id: "finished", attempt_id: "original", revision: 6, stop_target }]);
  });
}

test("Escape closes foreground controls without stopping the chat until an unconsumed chat Escape", async ({ page }) => {
  const session = { id: "escape-browser", agent_id: "escape-agent", name: "Running escape chat", backend: "codex",
    working_dir: "/tmp", created_at: "2026-11-14T00:00:00Z", status: "running", archived: false, can_observe_context: true };
  const dispatch = { generation: "escape-service", revision: 1, paused: false, active_request_id: "escape-request",
    active_operation: "message", items: [],
    stop_target: { kind: "request", request_id: "escape-request", attempt_id: "escape-attempt", revision: 1 } };
  const application = { id: "escape-app", name: "Escape App", description: "", icon: "⌨️", agent_id: session.agent_id,
    session_id: null, app_dir: "/tmp/escape-app", entrypoint: "index.html", status: "ready", error: null, archived: false,
    pinned: true, pin_order: 1, created_at: "2026-11-14T00:00:00Z", updated_at: "2026-11-14T00:00:00Z",
    last_built_at: null, backend: { state: "running", port: 8080 } };
  const commands: Record<string, unknown>[] = [];
  await mockChatHttp(page, (url) => url.pathname.startsWith("/api/"), async route => {
    const path = new URL(route.request().url()).pathname;
    const method = route.request().method();
    let data: unknown;
    if (method === "POST" && path === "/api/auth/login") data = { token: "escape-token" };
    else if (path === `/api/sessions/${session.id}/showme/resolve` && method === "POST") {
      return route.fulfill({ json: {
        metadata: { path: "note.md", absolute_path: "/tmp/note.md", source: "/tmp", canonical_path_id: "note.md",
          canonical_directory: { path: ".", path_id: "dir" }, kind: "markdown", size: 12 },
        target: { path: "note.md" },
      } });
    }
    else if (method !== "GET") return route.fallback();
    else if (path === "/api/auth/state") data = { accounts_exist: true };
    else if (path === "/api/auth/identity") data = { user_id: "escape-owner", label: "Owner", is_admin: true };
    else if (path === "/api/agents") data = [{ id: session.agent_id, name: "Octo", backend: "codex", is_system: true, pinned: true, archived: false }];
    else if (path === "/api/applications") data = [application];
    else if (path === "/api/backends") data = backendCatalogFixture(["codex"], "codex");
    else if (path === "/api/backends/codex/models") data = { models: [], reasoning_efforts: [], service_tiers: [] };
    else if (path === "/api/sessions") data = [session];
    else if (path === `/api/sessions/${session.id}`) data = { ...session, messages: [], next_message_seq: 0,
      oldest_loaded_seq: 0, has_more_messages: false, pending_questions: [], subagents: [], dispatch_state: dispatch,
      active_attempt: { request_id: "escape-request", attempt_id: "escape-attempt" } };
    else if (path === `/api/sessions/${session.id}/files`) return route.fulfill({ body: "# Preview note", contentType: "text/plain" });
    else if (path === `/api/sessions/${session.id}/submissions`) data = { items: [], next_cursor: null };
    else if (isEmptyChatCollection(path, [session.id])) data = [];
    return data === undefined ? route.fallback() : route.fulfill({ json: data });
  });
  await page.route("**/apps/escape-app/**", route => route.fulfill({ contentType: "text/html", body: "<p>Keyboard fixture</p>" }));
  let sendUnrelatedStatus: ((status: "running" | "idle") => void) | undefined;
  await routeMockChatSocket(page, "escape-token", (socket) => {
    sendUnrelatedStatus = (status) => socket.send(JSON.stringify({ type: "status", session_id: "unrelated-probe", status }));
  }, (command) => {
    const commandId = command.client_command_id;
    if (commands.length || command.type !== "interrupt" || command.session_id !== session.id ||
        command.request_id !== dispatch.active_request_id || command.attempt_id !== "escape-attempt" ||
        command.generation !== dispatch.generation || command.revision !== dispatch.revision ||
        typeof commandId !== "string" || !commandId || commandId.length > 128) return false;
    commands.push(command);
    return true;
  });
  await page.goto("/");
  await enterAccountCredentials(page, { username: "reader", password: "mock-password" });
  await page.locator(".agent-item", { hasText: "Octo" }).click();
  await page.locator(".session-item", { hasText: session.name }).click();
  await expect(page.getByRole("button", { name: "Stop", exact: true })).toBeVisible();
  const input = page.locator(".chat-input-bar textarea");
  await input.fill("Preserved draft 中文");

  await page.getByRole("button", { name: "Context remaining:", exact: false }).click();
  await expect(page.getByRole("dialog", { name: "Context details" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(commands).toEqual([]);

  // The settings dialog and the inline slash menu consume their closing Escape.
  const settings = page.getByRole("button", { name: /Conversation settings:/ });
  await settings.click();
  await expect(page.getByRole("dialog", { name: "Conversation settings" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(settings).toBeFocused();
  expect(commands).toEqual([]);
  await input.fill("/mo");
  await expect(page.locator(".slash-menu")).toBeVisible();
  const slashOption = page.locator('.slash-menu [role="option"]').first();
  await slashOption.focus();
  await expect(slashOption).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(page.locator(".slash-menu")).toHaveCount(0);
  await expect(input).toBeFocused();
  expect(commands).toEqual([]);
  await input.fill("/re");
  await expect(page.locator(".slash-menu")).toBeVisible();
  await input.press("Escape");
  await expect(page.locator(".slash-menu")).toHaveCount(0);
  expect(commands).toEqual([]);
  await input.fill("/showme note.md");
  await input.press("Enter");
  await expect(page.getByRole("heading", { name: "Preview note" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await expect(input).toBeFocused();
  expect(commands).toEqual([]);
  await input.fill("Preserved draft 中文");
  await input.press("Escape");
  await expect.poll(() => commands.length).toBe(1);
  expect(commands[0]).toMatchObject({ type: "interrupt", session_id: session.id, request_id: "escape-request", attempt_id: "escape-attempt" });
  await expect(input).toHaveValue("Preserved draft 中文");

  // Observe 20 unrelated-session status updates while viewing this chat.
  await page.evaluate(() => {
    const target = document.querySelector(".chat-view")!;
    (window as unknown as { __chatMutations?: number }).__chatMutations = 0;
    const observer = new MutationObserver((records) => {
      (window as unknown as { __chatMutations: number }).__chatMutations += records.length;
    });
    observer.observe(target, { childList: true, subtree: true, attributes: true, characterData: true });
    (window as unknown as { __disconnectObserver?: () => void }).__disconnectObserver = () => observer.disconnect();
  });
  for (let i = 0; i < 20; i++) sendUnrelatedStatus!(i % 2 === 0 ? "running" : "idle");
  await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))));
  const mutations = await page.evaluate(() => {
    (window as unknown as { __disconnectObserver?: () => void }).__disconnectObserver?.();
    return (window as unknown as { __chatMutations?: number }).__chatMutations ?? 0;
  });
  expect(mutations).toBe(0);

  await page.locator(".application-item", { hasText: "Escape App" }).click();
  const backend = page.getByTitle("Backend process"), iterate = page.locator(".btn-application-iterate");
  await backend.focus();
  await page.keyboard.press("Enter");
  await iterate.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("dialog")).toHaveCount(2);
  await page.locator(".application-request-input").focus();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog", { name: "Ask Octo for a change" })).toHaveCount(0);
  await expect(page.getByRole("dialog", { name: "Backend", exact: true })).toBeVisible();
  await backend.focus();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await iterate.focus();
  await page.keyboard.press("Enter");
  await page.getByLabel("Reload the app").focus();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  expect(commands).toHaveLength(1);
});
