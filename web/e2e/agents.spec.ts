import { accountToken, openAsCurrentAccount } from "./current-account";
import { test, expect, type Page } from "./test";
import { systemAgentId } from "./system-agent";
import type { BackendCatalog } from "../src/api";

const AGENTS_API = "http://localhost:8765/api/agents";
const SESSIONS_API = "http://localhost:8765/api/sessions";

async function openApp(page: Page) {
  await openAsCurrentAccount(page);
  await expect(page.locator(".agent-list-header h2")).toHaveText("Agents");
}

/** Open the active agent's settings via the account menu (no sidebar gear). */
async function openAgentSettings(page: Page) {
  await page.locator(".btn-account").click();
  await page.locator(".menu-agent-settings").click();
  await expect(page.locator(".agent-settings")).toBeVisible();
}

test.describe("Agents", () => {
  test.beforeEach(async ({ page }) => {
    await openApp(page);
  });

  test("selecting sessions keeps their sidebar positions", async ({ page, request }) => {
    const headers = { Authorization: `Bearer ${accountToken()}` };
    const response = await request.post(AGENTS_API, { headers, data: { name: "E2E Stable sessions" } });
    expect(response.ok()).toBe(true);
    const agent = await response.json();
    const sessions: { id: string; name: string }[] = [];
    for (const name of ["Stable first", "Stable middle", "Stable last"]) {
      const created = await request.post(`${AGENTS_API}/${agent.id}/sessions`, { headers, data: { name } });
      expect(created.ok()).toBe(true);
      sessions.push(await created.json());
    }
    try {
      await page.reload();
      await page.locator(".agent-item", { hasText: agent.name }).click();
      const rail = page.locator(".agent-group", { hasText: agent.name }).locator(".session-rail");
      const names = rail.locator(".session-name");
      await expect(names).toHaveCount(3);
      const order = await names.allTextContents();

      for (const [visit, name] of [order[0], order[1], order[0]].entries()) {
        const selected = sessions.find((session) => session.name === name)!;
        // Wait for the selected detail to render before checking sidebar order.
        const marker = `Loaded ${selected.name} on visit ${visit}`;
        await page.route((url) => url.pathname === "/api/sessions/" + selected.id, async (route) => {
          const response = await route.fetch();
          const detail = await response.json();
          await route.fulfill({ response, json: { ...detail, messages: [
            { role: "assistant", type: "text", seq: visit, content: marker },
          ], oldest_loaded_seq: visit, next_message_seq: visit + 1, message_count: 1 } });
        }, { times: 1 });
        await rail.locator(".session-item", { hasText: name }).click();
        await expect(page.locator(".chat-messages").getByText(marker, { exact: true })).toBeVisible();
        await expect(page.locator(".chat-header .crumb-current")).toHaveText(name);
        await expect(names).toHaveText(order);
      }
    } finally {
      for (const session of sessions) await request.delete(`${SESSIONS_API}/${session.id}`, { headers });
    }
  });

  test("creates an agent and a session under it", async ({ page }) => {
    await expect(page.locator(".agent-item .agent-name", { hasText: "Octo" })).toBeVisible();
    await page.locator(".btn-agent-add").click();
    await page.locator("#agent-name").fill("E2E Researcher");
    await page.locator("#agent-prompt").fill("You research diligently.");
    await page.locator(".btn-agent-save").click();

    // The new agent appears and becomes active.
    const agentRow = page.locator(".agent-item", { hasText: "E2E Researcher" });
    await expect(agentRow).toBeVisible();
    await agentRow.click();

    // Create a session under this agent (+ lives on the agent's own row).
    await agentRow.locator(".btn-session-add").click();
    await page
      .locator('.session-create input[placeholder="Session name"]')
      .fill("Agent Thread");
    await page.locator("button.btn-create").click();

    await expect(
      page.locator(".session-item .session-name", { hasText: "Agent Thread" })
    ).toBeVisible();
    // Chat header shows both the agent and the session.
    await expect(page.locator(".chat-header .crumb-current")).toHaveText("Agent Thread");
    // The header breadcrumb carries the agent, then the session.
    await expect(page.locator(".chat-header")).toContainText("E2E Researcher");
  });

  test("a delayed create receipt cannot revive a session archived by another client", async ({ page, request }) => {
    const witnessResponse = await request.post(SESSIONS_API, {
      headers: { Authorization: `Bearer ${accountToken()}` },
      data: { agent_id: await systemAgentId(request, SESSIONS_API, { Authorization: `Bearer ${accountToken()}` }), name: "E2E Archive witness" },
    });
    expect(witnessResponse.ok()).toBe(true);
    const witness = await witnessResponse.json();
    await page.reload();
    let created!: (id: string) => void;
    const serverCreated = new Promise<string>((resolve) => { created = resolve; });
    let release!: () => void;
    const receipt = new Promise<void>((resolve) => { release = resolve; });
    await page.route("**/api/agents/*/sessions", async (route) => {
      if (route.request().method() !== "POST") return route.fallback();
      const response = await route.fetch();
      created((await response.json()).id);
      await receipt;
      await route.fulfill({ response });
    });
    const agent = page.locator(".agent-item", { hasText: "Octo" });
    await agent.locator(".btn-session-add").click();
    const witnessRow = page.locator(".session-item .session-name", { hasText: "E2E Archive witness" });
    await expect(witnessRow).toBeVisible();
    await page.locator('.session-create input[placeholder="Session name"]').fill("E2E Delayed creation");
    await page.locator("button.btn-create").click();
    const id = await serverCreated;
    try {
      const archived = await request.post(`${SESSIONS_API}/${id}/archive?replace=false`, {
        headers: { Authorization: `Bearer ${accountToken()}` },
      });
      expect(archived.ok()).toBe(true);
      const witnessed = await request.post(`${SESSIONS_API}/${witness.id}/archive?replace=false`, {
        headers: { Authorization: `Bearer ${accountToken()}` },
      });
      expect(witnessed.ok()).toBe(true);
      // This later event on the same socket proves the earlier archive handler
      // ran before the delayed creation response is released.
      await expect(witnessRow).toHaveCount(0);
      const confirmed = page.waitForResponse((response) => response.url().endsWith("/api/sessions") && response.request().method() === "GET");
      release();
      await confirmed;
      await expect(page.locator(".session-item .session-name", { hasText: "E2E Delayed creation" })).toHaveCount(0);
    } finally {
      release();
      await request.delete(`${SESSIONS_API}/${id}`, { headers: { Authorization: `Bearer ${accountToken()}` } });
      await request.delete(`${SESSIONS_API}/${witness.id}`, { headers: { Authorization: `Bearer ${accountToken()}` } });
    }
  });

  test("edits an agent's system prompt and it persists", async ({ page }) => {
    // Create the agent.
    await page.locator(".btn-agent-add").click();
    await page.locator("#agent-name").fill("E2E Persisted");
    await page.locator("#agent-prompt").fill("first prompt");
    await page.locator(".btn-agent-save").click();

    const agentRow = page.locator(".agent-item", { hasText: "E2E Persisted" });
    await expect(agentRow).toBeVisible();

    // Make it the active agent, then edit via the account menu (no gear).
    await agentRow.click();

    await openAgentSettings(page);
    await expect(page.locator("#agent-prompt")).toHaveValue("first prompt");
    await page.locator("#agent-prompt").fill("second prompt — edited");
    await page.locator(".btn-agent-save").click();

    // Reopen again — the edit persisted (proves PATCH + store upsert).
    await openAgentSettings(page);
    await expect(page.locator("#agent-prompt")).toHaveValue(
      "second prompt — edited"
    );
  });

  test("the account menu edits whichever agent the sidebar has selected", async ({
    page,
  }) => {
    // Create an agent so there are at least two to switch between.
    await page.locator(".btn-agent-add").click();
    await page.locator("#agent-name").fill("E2E Rail");
    await page.locator("#agent-prompt").fill("rail prompt");
    await page.locator(".btn-agent-save").click();
    await expect(
      page.locator(".agent-item", { hasText: "E2E Rail" })
    ).toBeVisible();

    // The form opens on the active agent — the one we just created.
    await openAgentSettings(page);
    await expect(page.locator("#agent-name")).toHaveValue("E2E Rail");
    // An ordinary agent can be archived from here.
    await expect(page.locator(".btn-agent-archive")).toBeVisible();

    // Selecting Octo in the sidebar and reopening reseeds the form, and the
    // protected agent offers no Archive.
    await page.locator(".btn-agent-cancel").click();
    await page.locator(".agent-item", { hasText: "Octo" }).click();
    await openAgentSettings(page);
    await expect(page.locator("#agent-name")).toHaveValue("Octo");
    await expect(page.locator(".btn-agent-archive")).toHaveCount(0);

    // The sidebar "+" always opens a blank draft, whatever is selected.
    await page.locator(".btn-agent-add").click();
    await expect(page.locator("#agent-name")).toHaveValue("");
  });

  test("sets an agent's default harness to Codex and it persists", async ({
    page, request,
  }) => {
    const headers = { Authorization: `Bearer ${accountToken()}` };
    const response = await request.get("http://localhost:8765/api/backends", { headers });
    expect(response.ok()).toBe(true);
    const catalog: BackendCatalog = await response.json();
    expect(catalog.supported).toContain("codex");
    expect(catalog.available).toContain("claude-code");
    await page.locator(".btn-agent-add").click();
    await page.locator("#agent-name").fill("E2E Codex Agent");
    await expect(page.locator(".agent-backend-select")).toBeVisible();
    await page.locator(".btn-agent-backend-claude-code").click();
    await page.locator(".btn-subagent-add").click();
    await page.locator(".subagent-name").fill("reviewer");
    await page.getByPlaceholder(/when to use it/).fill("Review changes");
    const brief = page.getByPlaceholder("its own system prompt");
    await brief.fill("Inspect the patch");
    await page.locator(".btn-agent-backend-codex").click();
    await expect(brief).toHaveCount(0);
    await expect(page.getByText(/Claude Code sub-agents do not apply/)).toBeVisible();
    await page.locator(".btn-agent-backend-claude-code").click();
    await expect(brief).toHaveValue("Inspect the patch");
    await page.locator(".btn-agent-backend-codex").click();
    await expect(page.locator(".btn-agent-backend-codex")).toHaveAttribute(
      "aria-checked",
      "true"
    );
    await page.locator(".btn-agent-save").click();

    const row = page.locator(".agent-item", { hasText: "E2E Codex Agent" });
    await expect(row).toBeVisible();
    await row.click();

    // Reopen settings — the Codex default persisted.
    await openAgentSettings(page);
    await expect(page.locator("#agent-name")).toHaveValue("E2E Codex Agent");
    await expect(brief).toHaveCount(0);
    await expect(page.locator(".btn-agent-backend-codex")).toHaveAttribute(
      "aria-checked",
      "true"
    );

    await page.locator(".btn-agent-backend-claude-code").click();
    await expect(brief).toHaveValue("Inspect the patch");
    await page.locator(".btn-agent-backend-codex").click();
    await page.locator(".btn-agent-cancel").click();
    const form = page.getByRole("group", { name: "New session" });
    const openSessionForm = async () => {
      await row.getByRole("button", { name: "New session for E2E Codex Agent" }).click();
      await form.getByRole("button", { name: /working dir/ }).click();
    };
    const createSession = async (name: string, expectedEngine: string, override: string | null) => {
      await form.getByPlaceholder("Session name").fill(name);
      const receipt = page.waitForResponse((result) => result.request().method() === "POST"
        && /\/api\/agents\/[^/]+\/sessions$/.test(new URL(result.url()).pathname));
      await form.getByRole("button", { name: "Create session" }).click();
      const created = await receipt;
      expect(created.request().postDataJSON()).toMatchObject({ backend: override });
      expect(created.status()).toBe(201);
      const { id } = await created.json();
      const saved = await request.get(`${SESSIONS_API}/${id}`, { headers });
      expect(saved.ok()).toBe(true);
      expect(await saved.json()).toMatchObject({ name, backend: expectedEngine });
      await expect(form).toBeHidden();
    };
    await openSessionForm();
    const engine = form.getByLabel("Engine", { exact: true });
    const options = engine.locator("option");
    await expect(engine).toHaveValue("");
    await expect(options.first()).toContainText("Agent default (Codex");
    await expect(options).toHaveCount(catalog.available.length + 1);
    expect(await options.evaluateAll((rows) => rows.map((option) => (option as HTMLOptionElement).value)))
      .toEqual(["", ...catalog.available]);
    await createSession("Inherited Codex", "codex", null);

    await openSessionForm();
    await engine.selectOption("claude-code");
    await createSession("Detected override", "claude-code", "claude-code");
  });

  test("narrow header keeps Save visible without overflow and moves Archive to bottom lifecycle section", async ({ page }) => {
    await page.locator(".btn-agent-add").click();
    await page.locator("#agent-name").fill("E2E Narrow Form");
    await page.locator(".btn-agent-save").click();
    const row = page.locator(".agent-item", { hasText: "E2E Narrow Form" });
    await expect(row).toBeVisible();
    await row.click();
    await openAgentSettings(page);

    for (const width of [320, 360, 390, 412, 767, 768, 769, 1180]) {
      await page.setViewportSize({ width, height: 800 });
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth > window.innerWidth);
      expect(overflow, `width=${width} overflow`).toBe(false);
      await expect(page.locator(".page-header .btn-agent-save")).toBeVisible();
      await expect(page.locator(".page-header .btn-agent-cancel")).toBeVisible();
      const saveBox = (await page.locator(".page-header .btn-agent-save").boundingBox())!;
      expect(saveBox.x + saveBox.width, `width=${width} save right edge`).toBeLessThanOrEqual(width);
      expect(saveBox.height, `width=${width} save height`).toBeGreaterThanOrEqual(36);
      await expect(page.locator(".page-header .btn-agent-archive")).toHaveCount(0);
      await expect(page.locator(".agent-lifecycle-section .btn-agent-archive")).toBeVisible();
      if (width < 768) {
        await expect(page.locator(".agent-form-subbar .form-tabs")).toBeVisible();
        await expect(page.locator(".page-header .form-tabs")).toHaveCount(0);
      } else {
        await expect(page.locator(".page-header .form-tabs")).toBeVisible();
        await expect(page.locator(".agent-form-subbar")).toHaveCount(0);
      }
    }
  });

});
