import { accountToken, enterAccountCredentials } from "./current-account";
import { mkdirSync, writeFileSync } from "node:fs";
import { join } from "node:path";
/**
 * End-to-end coverage of applications (docs/implemented/applications.md).
 *
 * Two buckets:
 *
 *  - "Applications UI" — pure UI, no model. The sidebar section, the create
 *    pane, its validation, and returning to chat.
 *  - "Applications @llm" — the whole point of the feature, against the real
 *    `claude` CLI: describe an app → an agent builds it in its own directory →
 *    the built page renders in the main pane's iframe → ask for a change from
 *    that same pane → the change shows up → delete it.
 */

import { expect, test, type APIRequestContext, type Page } from "./test";

const SERVER_URL = "http://localhost:8765";
const API = `${SERVER_URL}/api`;

type AppRow = {
  id: string;
  name: string;
  status: string;
  session_id: string | null;
  app_dir: string;
};

const headers = { get Authorization() { return `Bearer ${accountToken()}`; } };
const jsonHeaders = { get Authorization() { return headers.Authorization; }, "Content-Type": "application/json" };

async function login(page: Page) {
  await page.goto("/");
  await enterAccountCredentials(page);
  await expect(page.locator(".agent-list-header")).toBeVisible();
}

async function getApp(request: APIRequestContext, name: string): Promise<AppRow> {
  const res = await request.get(`${API}/applications`, { headers });
  expect(res.ok()).toBeTruthy();
  const app = ((await res.json()) as AppRow[]).find((a) => a.name === name);
  expect(app, `application ${name} should exist`).toBeTruthy();
  return app!;
}

// ---------------------------------------------------------------------------
// Pure UI
// ---------------------------------------------------------------------------

test("directory navigation loads relative resources after the static redirect", async ({ page, request }) => {
  const agents = await (await request.get(`${API}/agents`, { headers })).json() as { id: string }[];
  const created = await request.post(`${API}/applications`, {
    headers: jsonHeaders,
    data: {
      name: "Static Directory Navigation", description: "Offline static files",
      agent_id: agents[0].id, entrypoint: "pages/index.html",
    },
  });
  expect(created.status()).toBe(201);
  const app = await created.json() as AppRow;
  const directory = "课程 # 1";
  const appPath = `/apps/${app.id}`;
  const nestedPath = `${appPath}/${encodeURIComponent(directory)}`;
  const paths = [
    { target: nestedPath, folder: join(app.app_dir, directory), name: "nested" },
    { target: appPath, folder: app.app_dir, name: "root" },
  ];
  await page.context().addCookies([
    { name: "octopus_app_token", value: accountToken(), domain: "localhost", path: "/apps" },
  ]);

  for (const { target, folder, name } of paths) {
    mkdirSync(join(folder, "pages"), { recursive: true });
    writeFileSync(join(folder, "pages", "index.html"), [
      '<meta charset="utf-8"><link rel="stylesheet" href="./style.css">',
      '<h1>Loading</h1><img src="./image.svg" alt="Sample">',
      '<script src="./script.js"></script>',
    ].join(""));
    writeFileSync(join(folder, "script.js"), `document.querySelector("h1").textContent = "${name} script loaded";`);
    writeFileSync(join(folder, "style.css"), "h1 { color: rgb(27, 43, 59); }");
    writeFileSync(join(folder, "image.svg"), '<svg xmlns="http://www.w3.org/2000/svg" width="12" height="12"/>');

    const query = "?view=preview%2fnotes&view=second";
    const response = await page.goto(target + query);
    expect(response?.status()).toBe(200);
    const url = new URL(page.url());
    expect(url.pathname + url.search).toBe(`${target}/${query}`);
    const heading = page.getByRole("heading");
    await expect(heading).toHaveText(`${name} script loaded`);
    await expect(heading).toHaveCSS("color", "rgb(27, 43, 59)");
    await expect(page.getByRole("img", { name: "Sample" })).toHaveJSProperty("naturalWidth", 12);
  }
});

test.describe("Applications UI", () => {
  async function draftApps(page: Page) {
    const rows = ["a", "b"].map((id, index) => ({
      id: `draft-${id}`, name: `Draft App ${id.toUpperCase()}`, description: "", icon: "📝",
      agent_id: "draft-agent", session_id: null, app_dir: `/tmp/draft-${id}`, entrypoint: "index.html",
      status: "ready", error: null, archived: false, pinned: true, pin_order: index,
      writer_exit_unconfirmed: false, latest_build: { state: "unknown", request_id: null, error: null },
      created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", last_built_at: null,
    }));
    await page.route(/\/api\/applications(?:\?.*)?$/, route => route.fulfill({ json: rows }));
    await page.route("**/apps/draft-*/**", route => route.fulfill({ contentType: "text/html", body: "<p>Local draft fixture</p>" }));
    return rows;
  }
  async function openDraft(page: Page, id: "A" | "B") {
    await page.locator(".application-item", { hasText: `Draft App ${id}` }).click();
    await page.locator(".btn-application-iterate").click();
    return page.locator(".application-request-input");
  }

  test("App text drafts survive refresh separately and clearing does not revive or submit them", async ({ page }) => {
    await draftApps(page);
    let builds = 0;
    await page.route("**/api/applications/draft-*/build", route => {
      builds++;
      return route.fulfill({ status: 503, json: { detail: "Unexpected build" } });
    });
    await login(page);
    await (await openDraft(page, "A")).fill("unsent A after deleted build session");
    await (await openDraft(page, "B")).fill("unsent B");
    await page.reload();
    await expect(await openDraft(page, "A")).toHaveValue("unsent A after deleted build session");
    await expect(page.locator(".btn-application-open-session")).toHaveCount(0);
    await expect(await openDraft(page, "B")).toHaveValue("unsent B");
    await page.locator(".application-request-input").fill("");
    await page.reload();
    await expect(await openDraft(page, "B")).toHaveValue("");
    expect(builds).toBe(0);
  });

  test("refresh after a refused App build restores only the original text", async ({ page }) => {
    await draftApps(page);
    let builds = 0;
    await page.route("**/api/applications/draft-a/build", route => {
      builds++;
      return route.fulfill({ status: 409, json: { detail: "Original agent archived" } });
    });
    await login(page);
    const original = "  keep this spacing  ";
    await (await openDraft(page, "A")).fill(original);
    const send = page.getByLabel("Send the change request");
    await send.click();
    const error = page.locator(".application-compose-error");
    await expect(error).toContainText("Original agent archived");
    await page.reload();
    await expect(await openDraft(page, "A")).toHaveValue(original);
    await expect(send).toBeEnabled();
    await expect(error).toHaveCount(0);
    expect(builds).toBe(1);
  });

  test("refresh after an invalid App receipt restores the text without resubmitting", async ({ page }) => {
    await draftApps(page);
    let builds = 0;
    await page.route("**/api/applications/draft-a/build", route => {
      builds++;
      return route.fulfill({ status: 200, contentType: "application/json", body: "null" });
    });
    await login(page);
    const draft = await openDraft(page, "A");
    await draft.fill("check the original session first");
    await page.getByLabel("Send the change request").click();
    await expect(page.locator(".application-compose-error")).toContainText("original build session");
    await expect(draft).toHaveValue("check the original session first");
    await page.reload();
    await expect(await openDraft(page, "A")).toHaveValue("check the original session first");
    expect(builds).toBe(1);
  });

  test("refresh after an unacknowledged App submission does not restore or resubmit the sent version", async ({ page }) => {
    const rows = await draftApps(page);
    let builds = 0;
    let release!: () => void;
    const receipt = new Promise<void>(resolve => { release = resolve; });
    await page.route("**/api/applications/draft-a/build", async route => {
      builds++;
      await receipt;
      await route.fulfill({ json: rows[0] }).catch(() => {});
    });
    try {
      await login(page);
      await (await openDraft(page, "A")).fill("submitted exactly once");
      await page.locator(".btn-application-request").click();
      await expect.poll(() => builds).toBe(1);
      await page.reload();
      release();
      await expect(await openDraft(page, "A")).toHaveValue("");
      await expect(page.locator(".btn-application-request")).toBeDisabled();
      expect(builds).toBe(1);
    } finally { release(); }
  });

  for (const action of ["restore", "delete", "archive"] as const) {
    const oldKind = action === "archive" ? "application_updated" : "application_archived";
    test(`a queued ${oldKind} frame cannot undo a confirmed App ${action}`, async ({ page, request }) => {
      const agents = await (await request.get(`${API}/agents`, { headers })).json() as { id: string }[];
      const created = await request.post(`${API}/applications`, {
        headers: jsonHeaders, data: { name: "Delayed archive", description: "Exercise App metadata", agent_id: agents[0].id },
      });
      expect(created.status()).toBe(201);
      const app = await created.json() as AppRow;

      let capture = false;
      let sendOldFrame: (() => void) | undefined;
      await page.routeWebSocket("**/ws?*", (socket) => {
        const server = socket.connectToServer();
        server.onMessage((message) => {
          const frame = JSON.parse(String(message));
          if (frame.application_id !== app.id) socket.send(message);
          else if (capture && frame.type === oldKind && (action !== "archive" || frame.application?.archived === false)) {
            sendOldFrame = () => socket.send(message);
          }
        });
        socket.onMessage((message) => server.send(message));
      });

      let holdReads = false;
      let confirming = false;
      let release!: () => void;
      const confirmation = new Promise<void>((resolve) => { release = resolve; });
      await page.route("**/api/applications", async (route) => {
        if (holdReads) {
          confirming = true;
          await confirmation;
        }
        await route.continue();
      });

      try {
        await login(page);
        const sidebar = page.locator(".application-item", { hasText: app.name });
        await sidebar.click();
        capture = action !== "archive";
        const archived = await request.post(`${API}/applications/${app.id}/archive`, { headers });
        expect(archived.status()).toBe(200);
        if (action === "archive") {
          capture = true;
          const restored = await request.post(`${API}/applications/${app.id}/unarchive`, { headers });
          expect(restored.status()).toBe(200);
        }
        await expect.poll(() => Boolean(sendOldFrame)).toBe(true);

        const endpoint = action === "restore" ? "/unarchive" : action === "archive" ? "/archive" : "";
        const [receipt] = await Promise.all([
          page.waitForResponse((response) => new URL(response.url()).pathname === `/api/applications/${app.id}${endpoint}` &&
            response.request().method() === (action === "delete" ? "DELETE" : "POST")),
          page.evaluate(async ({ id, action }) => {
            const { applications } = await new Function("return import('/src/lib/applicationList.ts')")();
            if (action === "restore") await applications.restore(id);
            else if (action === "archive") await applications.archive(id);
            else await applications.remove(id, false);
          }, { id: app.id, action }),
        ]);
        expect(receipt.status()).toBe(action === "delete" ? 204 : 200);
        // Wait for the list to accept the receipt or its confirming read before releasing the old frame.
        if (action === "restore") await expect(sidebar).toHaveClass(/\bactive\b/);
        else await expect(sidebar).toHaveCount(0);
        await page.waitForFunction(async () => {
          const { useSessionStore } = await new Function("return import('/src/stores/sessionStore.ts')")();
          return useSessionStore.getState().applicationReads.live.stale === false;
        });

        holdReads = true;
        sendOldFrame!();
        await expect.poll(() => confirming).toBe(true);
        if (action === "restore") {
          await expect(sidebar).toHaveClass(/\bactive\b/);
          await expect(page.locator(".application-view")).toBeVisible();
        } else {
          await expect(sidebar).toHaveCount(0);
          await expect(page.locator(".application-view")).toHaveCount(0);
        }
        if (action === "delete") {
          const archivedIds = await page.evaluate(async () => {
            const { useSessionStore } = await new Function("return import('/src/stores/sessionStore.ts')")();
            return useSessionStore.getState().archivedApplications.map((item: AppRow) => item.id);
          });
          expect(archivedIds).not.toContain(app.id);
        }
      } finally { release(); }
    });
  }

  test("a real live creation receipt cannot reopen an App deleted before delivery", async ({ page, request }) => {
    let captured: AppRow | undefined;
    let posts = 0;
    let release!: () => void;
    const hold = new Promise<void>(resolve => { release = resolve; });
    await page.route("**/api/applications", async (route) => {
      if (route.request().method() !== "POST") return route.continue();
      posts++;
      const receipt = await route.fetch();
      expect(receipt.status()).toBe(201);
      captured = await receipt.json() as AppRow;
      await hold;
      await route.fulfill({ response: receipt });
    });
    try {
      await login(page);
      await page.locator(".btn-application-add").click();
      const name = "Deleted before creation receipt";
      await page.getByLabel("Name", { exact: true }).fill(name);
      await page.getByLabel(/What problem does this app solve/).fill("Test the WebSocket deletion and HTTP receipt order");
      await page.getByRole("button", { name: "Start Build" }).click();
      await expect.poll(() => captured?.id).toBeTruthy();
      const sidebar = page.locator(".application-item", { hasText: name });
      await expect(sidebar).toBeVisible();
      const deletion = await request.delete(`${API}/applications/${captured!.id}`, { headers });
      expect(deletion.status()).toBe(204);
      await expect(sidebar).toHaveCount(0);
      release();
      await expect(page.getByRole("status").filter({ hasText: "The application was deleted." })).toBeVisible();
      await expect(page.locator(".application-view")).toHaveCount(0);
      await expect(sidebar).toHaveCount(0);
      expect(posts).toBe(1);
    } finally { release(); }
  });

  test("the sidebar section opens the create pane and validates it", async ({
    page,
  }) => {
    await login(page);

    const section = page.locator(".application-section");
    await expect(section).toBeVisible();
    await expect(section.locator("h2")).toHaveText("Applications");

    await page.locator(".btn-application-add").click();
    const pane = page.locator(".application-create");
    await expect(pane).toBeVisible();
    // Chat is hidden, not unmounted — it keeps its composer draft/scroll.
    await expect(page.locator(".main-pane")).toHaveClass(/hidden/);

    // "Start Build" stays disabled until there's both a name and a brief.
    const submit = page.locator("button.btn-application-create");
    await expect(submit).toBeDisabled();
    await page.locator("#app-name").fill("Draft Only");
    await expect(submit).toBeDisabled();
    await page.locator("#app-description").fill("Something");
    await expect(submit).toBeEnabled();

    // The agent picker is populated from the agent list.
    await expect(page.locator("#app-agent option")).not.toHaveCount(0);

    // The All tab lists every application — archived ones included — and is
    // where one comes back from (sidebar-pins.md §6).
    await page.locator(".btn-tab-all").click();
    await expect(page.locator(".library-empty, .item-library")).toBeVisible();
    await page.locator(".btn-tab-create").click();

    // Closing returns the pane to chat without creating anything.
    await page.locator(".btn-application-create-close").click();
    await expect(pane).toHaveCount(0);
    await expect(page.locator(".main-pane")).not.toHaveClass(/hidden/);
    await expect(
      page.locator(".application-item", { hasText: "Draft Only" })
    ).toHaveCount(0);
  });
});

// ---------------------------------------------------------------------------
// The real loop
// ---------------------------------------------------------------------------

test.describe("Applications @llm", () => {
  test.describe.configure({ timeout: 420_000 });

  test("an agent builds an app, it renders in the pane, and changes land", async ({
    page,
    request,
  }) => {
    await login(page);

    // --- create -----------------------------------------------------------
    await page.locator(".btn-application-add").click();
    await page.locator("#app-name").fill("E2E Hello App");
    await page.locator("#app-icon").fill("👋");
    await page
      .locator("#app-description")
      .fill(
        "A single static page whose only visible content is one <h1> element " +
          "containing the exact text HELLO OCTOPUS. No other text, no images, " +
          "no JavaScript. Keep it to a single index.html file."
      );
    await page.locator("button.btn-application-create").click();

    // The pane switches to the application immediately, showing the build.
    const view = page.locator(".application-view");
    await expect(view).toBeVisible({ timeout: 15_000 });
    await expect(page.locator(".application-title")).toHaveText("E2E Hello App");
    await expect(view.locator(".app-status-building").first()).toBeVisible();

    // The sidebar has it too, with a live status dot.
    const row = page.locator(".application-item", { hasText: "E2E Hello App" });
    await expect(row).toBeVisible();

    // --- the agent builds it ----------------------------------------------
    // The frame only mounts once the entrypoint exists on disk and the build
    // turn has ended (applications.md §4).
    const frame = page.locator("iframe.application-frame");
    await expect(frame).toBeVisible({ timeout: 300_000 });
    await expect(view.locator(".app-status-ready").first()).toBeVisible();
    // The sidebar row shows a dot only while something is unfinished — a
    // ready app is just a row, per the design.
    await expect(row.locator(".app-status-building")).toHaveCount(0);
    await expect(row.locator(".app-status-failed")).toHaveCount(0);

    await expect(
      page.frameLocator("iframe.application-frame").locator("h1")
    ).toContainText("HELLO OCTOPUS", { timeout: 30_000 });

    // The row on disk points at a real directory under the applications root.
    const app = await getApp(request, "E2E Hello App");
    expect(app.status).toBe("ready");
    expect(app.session_id).toBeTruthy();
    expect(app.app_dir).toContain("octopus-e2e-applications");

    // --- the app is served, and only to an authenticated caller -----------
    const served = await request.get(`${SERVER_URL}/apps/${app.id}/`, { headers });
    expect(served.ok()).toBeTruthy();
    expect(await served.text()).toContain("HELLO OCTOPUS");
    expect(served.headers()["cache-control"]).toBe("no-store");

    const anonymous = await request.get(`${SERVER_URL}/apps/${app.id}/`, {
      headers: {},
    });
    expect(anonymous.status()).toBe(401);

    // --- the app can talk to an agent -------------------------------------
    // The whole point of the agent API (app-agent-access.md): a running app
    // asks one of the user's own agents a question and gets prose back. Driven
    // through the real server here, exactly as the page's `fetch` would.
    const asked = await request.post(
      `${SERVER_URL}/apps/${app.id}/agent/ask`,
      {
        headers,
        data: {
          message:
            "What is the codeword in the document? Reply with the codeword " +
            "alone and nothing else.",
          context: "The agreed codeword is MARMALADE9981.",
        },
        timeout: 180_000,
      }
    );
    expect(asked.ok()).toBeTruthy();
    const answer = await asked.json();
    expect(answer.reply).toContain("MARMALADE9981");

    // It happened in a conversation owned by the app — and that conversation
    // stays out of the sidebar's agent rails.
    const threads = await (
      await request.get(`${SERVER_URL}/apps/${app.id}/agent/conversations`, {
        headers,
      })
    ).json();
    expect(threads.map((t: { id: string }) => t.id)).toContain(
      answer.conversation_id
    );
    // Unfold the owning agent so the assertion is about a rail that's
    // actually rendering sessions: the build session shows, the app's own
    // conversation doesn't.
    await page.locator(".agent-item", { hasText: "Octo" }).click();
    await expect(
      page.locator('.session-item:has-text("Build: E2E Hello App")')
    ).toBeVisible();
    await expect(
      page.locator(`.session-item:has-text("${threads[0].title}")`)
    ).toHaveCount(0);

    // --- ask for a change from the app pane -------------------------------
    // No composer bar under the page any more: it's the Iterate popover, which
    // also carries the link into the build session.
    await expect(page.locator(".application-compose")).toHaveCount(0);
    await page.locator(".btn-application-iterate").click();
    await page
      .locator(".application-request-input")
      .fill("Change the h1 text to exactly GOODBYE OCTOPUS. Change nothing else.");
    await page.locator("button.btn-application-request").click();

    // Back to building, then ready again — and the frame reloads itself.
    await expect(view.locator(".app-status-building").first()).toBeVisible({
      timeout: 30_000,
    });
    await expect(view.locator(".app-status-ready").first()).toBeVisible({
      timeout: 300_000,
    });
    await expect(
      page.frameLocator("iframe.application-frame").locator("h1")
    ).toContainText("GOODBYE OCTOPUS", { timeout: 30_000 });

    // The change ran in the SAME build session — no second session spawned.
    const after = await getApp(request, "E2E Hello App");
    expect(after.session_id).toBe(app.session_id);

    // --- the build session is a normal session ----------------------------
    await page.locator(".btn-application-iterate").click();
    await page.locator(".btn-application-open-session").click();
    await expect(page.locator(".application-view")).toHaveCount(0);
    await expect(page.locator(".chat-header")).toContainText("Build: E2E Hello App");

    // --- pins (sidebar-pins.md) --------------------------------------------
    // A new application is pinned. Unpinning it from the sidebar removes the
    // shortcut, not the app: it keeps serving, and the All tab still lists
    // it. (It would stay in the sidebar while it's the one open, so step off
    // it first.)
    await page.locator(".btn-application-add").click();
    await page.locator(".btn-tab-all").click();
    await row.hover();
    await row.locator(".btn-application-unpin").click();
    await expect(row).toHaveCount(0);
    expect(
      (await request.get(`${SERVER_URL}/apps/${app.id}/`, { headers })).status()
    ).toBe(200);
    const loose = page.locator(".library-unpinned .library-row", {
      hasText: "E2E Hello App",
    });
    await expect(loose).toBeVisible();
    await loose.locator(".btn-library-pin").click();
    await expect(row).toBeVisible();

    // --- archive ----------------------------------------------------------
    // The UI never deletes an application (sidebar-pins.md §6): archiving
    // from the All tab moves it to the Archived section with its files kept,
    // and Restore would bring it back exactly as it was.
    const libraryRow = page.locator(`.library-row[data-id="${app.id}"]`);
    page.once("dialog", (d) => d.accept());
    await libraryRow.locator(".btn-library-archive").click();
    await expect(page.locator(".library-archived", { hasText: "E2E Hello App" })).toBeVisible();
    await expect(row).toHaveCount(0);
    await expect(libraryRow.locator(".btn-library-delete")).toHaveCount(0);
    const archivedRow = await request.get(`${API}/applications/${app.id}`, { headers });
    expect((await archivedRow.json()).archived).toBe(true);
    // The build conversation is untouched either way.
    const session = await request.get(`${API}/sessions/${app.session_id}`, {
      headers: jsonHeaders,
    });
    expect(session.ok()).toBeTruthy();
  });
});
