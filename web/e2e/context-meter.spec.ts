import { isEmptyChatCollection, mockChatHttp, mockChatSocket, mockChatTest as test } from "./mock-chat";
import { backendCatalogFixture } from "../src/test-support/backendCatalog";
import { expect, type WebSocketRoute } from "./test";
import { enterAccountCredentials } from "./current-account";
import { contextState } from "../src/lib/sessionContext.fixture";
import type { ContextState } from "../src/lib/sessionContext";

for (const [width, colorScheme] of [[1280, "light"], [390, "dark"]] as const) {
  test.describe(`Context meter ${width}px ${colorScheme}`, () => {
    test.use({ viewport: { width, height: 844 }, colorScheme, isMobile: width < 768, hasTouch: width < 768 });

    test("shows remaining beside Attach file, readable details and persistent stale state", async ({ page }) => {
      test.setTimeout(15_000);
      const session = { id: "context-browser", agent_id: "context-agent", name: "Context observation",
        backend: "codex", status: "idle", archived: false, can_observe_context: true,
        working_dir: "/tmp", created_at: "2026-11-07T00:00:00Z" };
      const dispatch = { generation: "context-service", revision: 1, paused: false,
        active_request_id: null, active_operation: null, items: [] };
      let state: ContextState = contextState();
      state.sample!.used_tokens = 700;
      let socket: WebSocketRoute;
      const writes: string[] = [];
      await mockChatHttp(page, (url) => url.pathname.startsWith("/api/"), async (route) => {
        const path = new URL(route.request().url()).pathname;
        const method = route.request().method();
        if (method !== "GET" && path !== "/api/auth/login") writes.push(path);
        let data: unknown;
        if (method === "POST" && path === "/api/auth/login") data = { token: "browser-token" };
        else if (method !== "GET") return route.fallback();
        else if (path === "/api/auth/state") data = { accounts_exist: true };
        else if (path === "/api/auth/identity") data = { user_id: "context-user", label: "Operator", is_admin: false };
        else if (path === "/api/agents") data = [{ id: session.agent_id, name: "Octo", backend: "codex", pinned: true, is_system: true }];
        else if (path === "/api/backends") data = backendCatalogFixture(["codex"], "codex");
        else if (path === "/api/sessions") data = [session];
        else if (path === `/api/sessions/${session.id}`) data = { ...session, messages: [],
          active_attempt: null, pending_questions: [], subagents: [], next_message_seq: 0,
          oldest_loaded_seq: null, has_more_messages: false, dispatch_state: dispatch,
          context_generation: dispatch.generation, context_state: state };
        else if (path === `/api/sessions/${session.id}/submissions`) data = { items: [], next_cursor: null };
        else if (isEmptyChatCollection(path, [session.id])) data = [];
        return data === undefined ? route.fallback() : route.fulfill({ json: data });
      });
      await mockChatSocket(page, "browser-token", (ws) => { socket = ws; });
      const open = async () => {
        if (width < 768) await page.getByRole("button", { name: "Toggle sidebar", exact: true }).click();
        await page.locator(".agent-item", { hasText: "Octo" }).click();
        await page.locator(".session-item", { hasText: session.name }).click();
      };
      await page.goto("/");
      await expect(page.locator("#username")).toBeVisible({ timeout: 5_000 });
      await enterAccountCredentials(page, { username: "reader", password: "mock-password" });
      await open();
      const meter = page.getByRole("button", { name: "Context remaining: 30%", exact: true });
      await expect(meter).toBeVisible();
      await expect(meter).toHaveAttribute("data-tone", "amber");
      const attach = await page.getByRole("button", { name: "Attach file", exact: true }).boundingBox();
      const ring = await meter.boundingBox();
      expect(ring!.x - (attach!.x + attach!.width)).toBeGreaterThanOrEqual(0);
      expect(ring!.x - (attach!.x + attach!.width)).toBeLessThan(16);
      const contrast = await meter.evaluate((element) => {
        const canvas = document.createElement("canvas");
        canvas.width = canvas.height = 1;
        const context = canvas.getContext("2d")!;
        const luminance = (color: string) => {
          context.fillStyle = color;
          context.fillRect(0, 0, 1, 1);
          const values = [...context.getImageData(0, 0, 1, 1).data].slice(0, 3).map((value) => {
            const channel = value / 255;
            return channel <= .04045 ? channel / 12.92 : ((channel + .055) / 1.055) ** 2.4;
          });
          return .2126 * values[0] + .7152 * values[1] + .0722 * values[2];
        };
        const foreground = luminance(getComputedStyle(element.querySelector("span")!).color);
        const background = luminance(getComputedStyle(document.querySelector(".chat-input-bar")!).backgroundColor);
        return (Math.max(foreground, background) + .05) / (Math.min(foreground, background) + .05);
      });
      expect(contrast).toBeGreaterThanOrEqual(4.5);
      if (width < 768) await meter.tap();
      else { await meter.focus(); await meter.press("Enter"); }
      const details = page.getByRole("dialog", { name: "Context details" });
      await expect(details).toBeVisible();
      await expect(details).toContainText("700 / 1,000 tokens");
      await expect(details.getByRole("button", { name: /compact/i })).toHaveCount(0);
      const box = await details.boundingBox();
      expect(box!.x).toBeGreaterThanOrEqual(0);
      expect(box!.x + box!.width).toBeLessThanOrEqual(width);
      await page.keyboard.press("Escape");
      await expect(details).not.toBeVisible();
      if (width >= 768) await expect(meter).toBeFocused();
      state = { ...state, revision: 2, validity: "stale",
        invalidation: { reason: "compacted", observed_at: "2026-11-07T08:00:00Z" } };
      socket!.send(JSON.stringify({ type: "context_state", session_id: session.id,
        generation: dispatch.generation, context_state: state }));
      await expect(page.getByRole("button", { name: "Context remaining: —", exact: true })).toContainText("Awaiting update");
      await page.reload();
      await open();
      await expect(page.getByRole("button", { name: "Context remaining: —", exact: true })).toContainText("Awaiting update");
      if (width < 768) {
        socket!.send(JSON.stringify({ type: "dispatch_state", session_id: session.id, dispatch_state: {
          ...dispatch, revision: 2, active_request_id: "original", active_operation: "message", input_action: "unsupported",
          stop_target: { kind: "request", request_id: "original", attempt_id: null, revision: 2 },
        } }));
        socket!.send(JSON.stringify({ type: "status", session_id: session.id, status: "running" }));
        const stop = page.getByRole("button", { name: "Stop", exact: true });
        await expect(stop).toBeVisible();
        const info = page.getByRole("button", { name: "Send action details" });
        for (const narrow of [320, 720]) {
          await page.setViewportSize({ width: narrow, height: 844 });
          await info.tap();
          const tooltip = page.getByRole("tooltip");
          await expect(tooltip).toHaveText("Queue because this setup does not support additions to a running turn.");
          await expect(tooltip).toBeInViewport({ ratio: 1 });
          await expect(stop).toBeInViewport({ ratio: 1 });
          await expect(page.getByRole("button", { name: "Queue message" })).toBeInViewport({ ratio: 1 });
          await expect(page.getByRole("button", { name: "Context remaining: —" })).toContainText("Awaiting update");
          await page.keyboard.press("Escape");
          await expect(tooltip).toHaveCount(0);
        }
        await page.setViewportSize({ width: 720, height: 320 });
        await page.mouse.move(0, 0);
        const input = page.locator(".chat-input-bar textarea");
        await input.fill("/");
        const menu = page.getByRole("listbox", { name: "Slash commands" });
        await info.tap();
        const hint = page.getByRole("tooltip");
        await expect(hint).toHaveText("Queue because this setup does not support additions to a running turn.");
        await expect(hint).toBeInViewport({ ratio: 1 });
        await expect(menu).toBeInViewport({ ratio: 1 });
        await expect(input).toHaveValue("/");
        await page.keyboard.press("Escape");
        await expect(hint).toHaveCount(0);
        await menu.getByRole("option").first().hover();
        await input.press("ArrowUp");
        const last = menu.getByRole("option").last();
        await expect(last).toHaveAttribute("aria-selected", "true");
        await expect(last.getByText("/reset", { exact: true })).toBeInViewport({ ratio: 1 });
        await expect(input).toHaveValue("/");
        await input.press("Enter");
        await expect(input).toHaveValue("/reset ");
        await expect(stop).toBeVisible();
      }
      expect(writes).toEqual([]);
    });
  });
}
