import { accountToken, enterAccountCredentials } from "./current-account";
import { expect, test, type Page } from "./test";
import { systemAgentId } from "./system-agent";
import { deferred } from "../src/test-support/deferred";

const API = "http://localhost:8765/api";
const headers = { get Authorization() { return `Bearer ${accountToken()}`; } };
async function select(page: Page, name: string) {
  const agent = page.locator(".agent-item", { hasText: "Octo" });
  await expect(agent).toBeVisible();
  const row = page.locator(".session-item", { hasText: name });
  if (!(await row.isVisible())) await agent.click();
  await row.click();
  await expect(page.locator(".conn-status.on")).toBeVisible();
}

test("shared chat text survives refresh, while clearing, sending, deletion and sign-out never revive it", async ({ page, request }) => {
  const sent: Record<string, unknown>[] = [];
  await page.routeWebSocket(/\/ws(?:\?|$)/, socket => {
    const server = socket.connectToServer();
    socket.onMessage(message => {
      const data = JSON.parse(String(message));
      if (data.type !== "send_message") { server.send(message); return; }
      sent.push(data);
      socket.send(JSON.stringify({ type: "submission", session_id: data.session_id,
        client_request_id: data.client_request_id, accepted: true, request_id: "observed-message" }));
    });
  });
  const rows: { id: string; name: string }[] = [];
  try {
    for (const suffix of ["A", "B"]) {
      const response = await request.post(`${API}/sessions`, { headers, data: {
        agent_id: await systemAgentId(request, `${API}/sessions`, headers), name: `Shared chat draft ${suffix}`,
      } });
      expect(response.ok()).toBeTruthy(); rows.push(await response.json());
    }
    await page.goto("/"); await enterAccountCredentials(page); await select(page, rows[0].name);
    const input = page.locator(".chat-input-bar textarea");
    await input.fill("Unsent shared text 中文");
    await select(page, rows[1].name);
    await expect(input).toHaveValue("Unsent shared text 中文");
    await page.reload(); await select(page, rows[0].name);
    await expect(input).toHaveValue("Unsent shared text 中文");
    expect(sent).toHaveLength(0);
    await input.fill("");
    await page.reload(); await select(page, rows[0].name);
    await expect(input).toHaveValue("");
    await input.fill("Explicit message only");
    await page.getByRole("button", { name: "Send message" }).click();
    await expect.poll(() => sent.length).toBe(1);
    await page.reload(); await select(page, rows[0].name);
    await expect(input).toHaveValue("");
    expect(sent).toHaveLength(1);
    await input.fill("Delete current shared text");
    expect((await request.delete(`${API}/sessions/${rows[0].id}`, { headers })).ok()).toBeTruthy();
    await expect(page.locator(".session-item", { hasText: rows[0].name })).toHaveCount(0);
    await page.reload(); await select(page, rows[1].name);
    await expect(input).toHaveValue("");
    await input.fill("Private before sign-out");
    await page.getByRole("button", { name: "Account menu" }).click();
    await page.getByRole("menuitem", { name: "Sign out" }).click();
    await enterAccountCredentials(page); await select(page, rows[1].name);
    await expect(input).toHaveValue("");
    expect(sent).toHaveLength(1);
  } finally {
    for (const row of rows) await request.delete(`${API}/sessions/${row.id}`, { headers }).catch(() => {});
  }
});

test("a previously allowed stored input stays blocked while a replacement credential is checked", async ({ page, request, account }) => {
  if (!account) throw new Error("Expected a test account");
  const response = await request.post(`${API}/sessions`, { headers, data: {
    agent_id: await systemAgentId(request, `${API}/sessions`, headers), name: "Recheck stored input",
  } });
  expect(response.ok()).toBeTruthy();
  const row = await response.json();
  const release = deferred<void>();
  const replacementRead = deferred<void>();
  let sends = 0;
  try {
    await page.routeWebSocket(/\/ws(?:\?|$)/, socket => {
      const server = socket.connectToServer();
      socket.onMessage(message => {
        if (JSON.parse(String(message)).type === "send_message") sends++;
        else server.send(message);
      });
    });
    await page.route(`**/api/sessions/${row.id}/submission?client_id=stored-input`, async route => {
      const replacement = route.request().headers().authorization === headers.Authorization;
      if (replacement) {
        replacementRead.resolve();
        await release.promise;
      }
      await route.fulfill({ json: {
        session_id: row.id, client_request_id: "stored-input", request_id: "original", accepted: true, operation: "message",
        execution: { state: "withdrawn", delivery_state: "none", recoverable_input: !replacement },
      } });
    });
    await page.goto("/");
    await enterAccountCredentials(page);
    await select(page, row.name);
    await page.evaluate(({ owner, sessionId }) => {
      sessionStorage.setItem("octopus.text-draft.v1:" + JSON.stringify([owner, "chat-snapshot", "shared"]), JSON.stringify({
        text: "Stored input", recovery: { sessionId, clientId: "stored-input", requiredFiles: 0, opening: false }, openings: [],
      }));
    }, { owner: account.user_id, sessionId: row.id });
    await page.reload();
    await select(page, row.name);
    const send = page.getByRole("button", { name: "Send message" });
    await expect(page.getByText(/Recovered draft/)).toBeVisible();
    await expect(send).toBeEnabled();
    // Use the same isolated account's other bearer, keeping this tab's snapshot.
    await page.evaluate(token => localStorage.setItem("octopus_token", token), accountToken());
    await page.reload();
    await select(page, row.name);
    await replacementRead.promise;
    await expect(page.getByText(/Checking the original input/)).toBeVisible();
    await expect(send).toBeDisabled();
    await page.locator(".chat-input-bar textarea").press("Enter");
    release.resolve();
    await expect(page.getByText(/This draft is read-only/)).toBeVisible();
    await expect(page.locator(".chat-input-bar textarea")).toHaveValue("Stored input");
    expect(sends).toBe(0);
  } finally {
    release.resolve();
    await request.delete(`${API}/sessions/${row.id}`, { headers });
  }
});

test("discarding damaged tab data saves new edits without sending, closing or uploading", async ({ page, request }) => {
  const writes: string[] = [];
  await page.routeWebSocket(/\/ws(?:\?|$)/, socket => {
    const server = socket.connectToServer();
    socket.onMessage(message => {
      if (JSON.parse(String(message)).type === "send_message") writes.push("send");
      else server.send(message);
    });
  });
  await page.route("**/api/sessions/*/**", route => {
    const req = route.request();
    if (req.method() === "POST" && /\/(attachments|submission)(\/|$)/.test(new URL(req.url()).pathname)) {
      writes.push(req.url());
      return route.abort();
    }
    return route.continue();
  });
  const response = await request.post(`${API}/sessions`, { headers, data: {
    agent_id: await systemAgentId(request, `${API}/sessions`, headers), name: "Damaged draft",
  } });
  expect(response.ok()).toBeTruthy();
  const row = await response.json();
  try {
    await page.goto("/"); await enterAccountCredentials(page); await select(page, row.name);
    const input = page.locator(".chat-input-bar textarea");
    await input.fill("Stale local draft");
    await page.evaluate(() => {
      const key = Object.keys(sessionStorage).find(key => key.endsWith(',"chat","shared"]'));
      if (!key) throw new Error("Missing shared draft");
      sessionStorage.setItem(key.replace(',"chat",', ',"chat-snapshot",'), "{");
    });
    await page.reload(); await select(page, row.name);
    await expect(input).toHaveValue("");
    await expect(page.getByText("Stale local draft", { exact: true })).toBeVisible();
    await input.fill("Keep this edit");
    await page.getByTestId("attachment-file-input").setInputFiles({
      name: "new.txt", mimeType: "text/plain", buffer: Buffer.from("new"),
    });
    page.once("dialog", dialog => dialog.accept());
    await page.getByRole("button", { name: "Discard damaged data" }).click();
    await expect(page.getByRole("button", { name: "Upload new.txt" })).toBeEnabled();
    await page.reload(); await select(page, row.name);
    await expect(input).toHaveValue("Keep this edit");
    await expect(page.getByRole("button", { name: "Discard damaged data" })).toHaveCount(0);
    expect(writes).toEqual([]);
  } finally { await request.delete(`${API}/sessions/${row.id}`, { headers }).catch(() => {}); }
});

test("refresh after unknown compact never restores its command or replays its POST, even after storage refusal", async ({ page, request }) => {
  let posts = 0;
  await page.route("**/api/sessions/*/submission**", route => {
    if (route.request().method() === "POST") { posts++; return route.abort("failed"); }
    if (new URL(route.request().url()).searchParams.has("client_id")) return route.fulfill({ status: 404, body: "Missing" });
    return route.continue();
  });
  const response = await request.post(`${API}/sessions`, { headers, data: {
    agent_id: await systemAgentId(request, `${API}/sessions`, headers), name: "Consumed compact refresh",
  } });
  expect(response.ok()).toBeTruthy();
  const row = await response.json() as { id: string; name: string };
  try {
    await page.goto("/"); await enterAccountCredentials(page); await select(page, row.name);
    const input = page.locator(".chat-input-bar textarea");
    await input.fill("/compact");
    await page.getByRole("button", { name: "Send message" }).click();
    await expect(page.getByRole("button", { name: "Retry admission confirmation" })).toBeVisible();
    await expect(input).toHaveValue("/compact");
    await page.reload(); await select(page, row.name);
    await expect(input).toHaveValue("");
    await expect(page.getByRole("button", { name: "Retry admission confirmation" })).toHaveCount(0);
    expect(posts).toBe(1);
    await page.evaluate(() => {
      const original = Storage.prototype.setItem;
      Storage.prototype.setItem = function(key, value) {
        if (this === sessionStorage) throw new DOMException("denied", "SecurityError");
        original.call(this, key, value);
      };
    });
    await input.fill("Still editable after storage refusal");
    await expect(page.getByText(/Text draft could not be saved/)).toBeVisible();
    await expect(page.getByRole("button", { name: "Send message" })).toBeEnabled();
    await input.fill("");
    await page.reload(); await select(page, row.name);
    await expect(input).toHaveValue("");
    expect(posts).toBe(1);
  } finally { await request.delete(`${API}/sessions/${row.id}`, { headers }).catch(() => {}); }
});

test("ordinary message refresh checks admission once without replaying WS or POST", async ({ page, request }) => {
  const sent: Record<string, unknown>[] = [];
  const submissionPosts: string[] = [];
  let gets = 0;
  let admitted = false;
  await page.routeWebSocket(/\/ws(?:\?|$)/, socket => {
    const server = socket.connectToServer();
    socket.onMessage(message => {
      const data = JSON.parse(String(message));
      if (data.type !== "send_message") { server.send(message); return; }
      sent.push(data);
      // Drop the WS reply frame to simulate disconnect before/after admission.
    });
  });
  await page.route("**/api/sessions/*/submission**", route => {
    const req = route.request();
    const url = new URL(req.url());
    if (req.method() === "POST") {
      submissionPosts.push(req.url());
      return route.abort();
    }
    if (url.searchParams.has("client_id")) {
      gets++;
      if (!admitted) return route.fulfill({ status: 404, body: "Missing" });
      return route.fulfill({ json: {
        accepted: true, operation: "message", session_id: sent[0]?.session_id,
        client_request_id: url.searchParams.get("client_id"), request_id: "srv-req-1",
        execution: { state: "accepted", delivery_state: "delivered", recoverable_input: false },
      } });
    }
    return route.continue();
  });
  const response = await request.post(`${API}/sessions`, { headers, data: {
    agent_id: await systemAgentId(request, `${API}/sessions`, headers), name: "Ordinary refresh check",
  } });
  expect(response.ok()).toBeTruthy();
  const row = await response.json() as { id: string; name: string };
  try {
    await page.goto("/"); await enterAccountCredentials(page); await select(page, row.name);
    const input = page.locator(".chat-input-bar textarea");
    await input.fill("Ordinary tracked message");
    await page.getByRole("button", { name: "Send message" }).click();
    await expect.poll(() => sent.length).toBe(1);
    await expect(input).toHaveValue("");
    const originalId = String(sent[0].client_request_id);

    // Reload while server has not yet recorded admission -> auto GET once, card remains.
    await page.reload(); await select(page, row.name);
    await expect.poll(() => gets).toBe(1);
    await expect(page.getByText(originalId)).toBeVisible();
    await expect(page.getByRole("button", { name: "Discard local tracking" })).toBeVisible();
    expect(sent).toHaveLength(1);
    expect(submissionPosts).toHaveLength(0);

    // Manual recheck after server admits -> settles silently.
    admitted = true;
    await page.getByRole("button", { name: "Retry admission confirmation" }).click();
    await expect(page.getByText(originalId)).toHaveCount(0);
    expect(sent).toHaveLength(1);
    expect(submissionPosts).toHaveLength(0);
    expect(gets).toBe(2);
  } finally { await request.delete(`${API}/sessions/${row.id}`, { headers }).catch(() => {}); }
});
