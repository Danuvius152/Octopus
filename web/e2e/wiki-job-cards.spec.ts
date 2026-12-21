import { accountToken, openAsCurrentAccount } from "./current-account";
import { expect, test, type Page, type WebSocketRoute } from "./test";
import { systemAgentId } from "./system-agent";
import { wikiJob } from "../src/lib/wikiJobs.fixture";
import { restoreSession } from "./session-restoration";

const API = "http://localhost:8765/api";
const headers = { get Authorization() { return `Bearer ${accountToken()}`; } };

async function openSession(page: Page, name: string) {
  const agent = page.locator(".agent-item", { hasText: "Octo" });
  await expect(agent).toBeVisible();
  const row = page.locator(".session-item", { hasText: name });
  if (!(await row.isVisible())) await agent.click();
  await row.click();
  await expect(page.locator(".conn-status.on")).toBeVisible();
}

test("settled Wiki success leaves chat activity, with outputs still reachable after reload", async ({ page, request }) => {
  // Controlled HTTP/WS observations exercise the real ChatView consumer;
  // the separate persistence fixture covers product DB delivery.
  const created = await request.post(`${API}/sessions`, {
    headers, data: { agent_id: await systemAgentId(request, `${API}/sessions`, headers), name: "Completed Wiki history" },
  });
  expect(created.ok()).toBeTruthy();
  const session = await created.json();
  let card = wikiJob();
  let socket: WebSocketRoute | undefined;
  await page.routeWebSocket(/\/ws(?:\?|$)/, (ws) => { socket = ws; ws.connectToServer(); });
  await page.route(`**/api/sessions/${session.id}/wiki-jobs?*`, (route) => route.fulfill({ json: [card] }));
  await page.route("**/api/wiki/jobs/job-1/details?*", (route) => route.fulfill({ status: 404, json: { detail: "Wiki job not found" } }));
  const change = (updates: Partial<typeof card>) => {
    card = { ...card, ...updates, state_version: card.state_version + 1 };
    expect(socket).toBeDefined();
    socket!.send(JSON.stringify({ type: "wiki_job_changed", session_id: session.id,
      vault_id: card.vault_id, job_id: card.job_id, state_version: card.state_version }));
  };
  try {
    await openAsCurrentAccount(page);
    await openSession(page, session.name);
    const activity = page.locator('[data-wiki-job="job-1"]');
    await expect(activity).toHaveAttribute("data-status", "running");
    change({ status: "completed", current_index_pending: 1, effects: { recorded: 1, applied: 1, index_pending: 1 } });
    await expect(activity).toContainText("Indexing is unconfirmed for one or more saved versions");
    change({ current_index_pending: 0, effects: { recorded: 2, applied: 2, index_pending: 1 }, outcome_count: 1,
      outcome_refs: [{ doc_id: "document", path: "Library/note.md", revision: "a".repeat(64) }] });
    await expect(activity).toHaveCount(0);
    const history = page.getByRole("button", { name: "Completed maintenance (1 loaded)" });
    await expect(history).toHaveAttribute("aria-expanded", "false");
    await history.click();
    await expect(activity).toHaveAttribute("data-status", "completed");
    await expect(activity).toContainText("Earlier versions without confirmed indexing (1) are covered");
    await activity.getByText("Saved outputs (1)").click();
    await expect(activity).toContainText("Library/note.md");
    await activity.getByRole("button", { name: "Task details" }).click();
    await expect(activity).toContainText("Task details are unavailable. The saved summary remains here.");
    await page.reload();
    await openSession(page, session.name);
    await expect(history).toHaveAttribute("aria-expanded", "false");
    await expect(activity).toHaveCount(0);
    await history.click();
    await expect(activity).toContainText("Saved outputs (1)");
  } finally {
    await request.delete(`${API}/sessions/${session.id}`, { headers });
  }
});

test("Wiki cards persist, cancel their displayed attempt, and catch up after reconnect", async ({ page, context, request }) => {
  test.setTimeout(60_000);
  const created = await request.post(`${API}/sessions`, {
    headers, data: { agent_id: await systemAgentId(request, `${API}/sessions`, headers), name: "Persistent Wiki cards", },
  });
  expect(created.ok()).toBeTruthy();
  const session = await created.json();
  const fixture = `${API}/_e2e/wiki-cards/${session.id}`;
  const prepared = await request.post(fixture, { headers });
  expect(prepared.ok(), await prepared.text()).toBeTruthy();
  const scope = await prepared.json();
  const jobs: string[] = [];
  const sockets: WebSocketRoute[] = [];
  let disconnected = false;
  await page.routeWebSocket(/\/ws(?:\?|$)/, (socket) => {
    if (disconnected) { socket.close(); return; }
    sockets.push(socket);
    socket.connectToServer();
  });
  const submit = async (key: string) => {
    const result = await request.post(`${API}/wiki/maintain`, {
      headers: { Authorization: `Bearer ${scope.token}` },
      data: { idempotency_key: key, paths: ["note.md"], scope: "Browser persistence control" },
    });
    expect(result.ok(), await result.text()).toBeTruthy();
    const job = await result.json();
    jobs.push(job.id);
    expect(job.status).toBe("queued");
    expect(job.attempt).toBe(0);
    expect((await request.post(`${fixture}/deliver`, { headers })).ok()).toBeTruthy();
    return job;
  };
  const settled = async (jobId: string) => {
    await expect.poll(async () => {
      const response = await request.get(`${API}/wiki/jobs/${jobId}`, { headers });
      expect(response.ok()).toBeTruthy();
      return (await response.json()).settlement_phase;
    }).toBe("confirmed");
    // This fixture pauses the real receiver. Deliver after the original owner
    // settles, so the committed card includes its final cancellation evidence.
    expect((await request.post(`${fixture}/deliver`, { headers })).ok()).toBeTruthy();
  };
  try {
    await openAsCurrentAccount(page);
    await page.locator(".agent-item", { hasText: "Octo" }).click();
    await page.locator(".session-item", { hasText: session.name }).click();
    await expect(page.locator(".conn-status.on")).toBeVisible();
    const first = await submit("browser-card-first");
    const card = page.locator(`[data-wiki-job="${first.id}"]`);
    await expect(card).toHaveAttribute("data-status", "queued");
    const control = page.waitForResponse((value) => value.url().endsWith(`/wiki/jobs/${first.id}/cancel`));
    await card.getByRole("button", { name: "Cancel maintenance" }).click();
    const response = await control;
    expect(response.ok()).toBeTruthy();
    expect(["pending", "confirmed"]).toContain((await response.json()).settlement_phase);
    expect(response.request().postDataJSON()).toEqual({
      expected_attempt: 0, expected_vault_id: scope.vault_id, operation_id: expect.stringMatching(/^[a-f\d-]{36}$/),
    });
    await settled(first.id);
    const received = await (await request.get(`${API}/sessions/${session.id}/wiki-jobs`, { headers })).json();
    expect(received[0].settlement_phase).toBe("confirmed");
    await expect(card).toHaveAttribute("data-status", "cancelled");
    await card.getByRole("button", { name: "Task details" }).click();
    await expect(card.getByRole("dialog", { name: "Wiki task details" })).toBeVisible();
    await expect(card.getByRole("button", { name: "Continue unfinished work" })).toBeVisible();
    await expect(card.getByRole("button", { name: "Verify saved result and index" })).toBeVisible();
    await card.getByRole("button", { name: "Close details" }).click();

    const second = await submit("browser-card-second");
    const secondCard = page.locator(`[data-wiki-job="${second.id}"]`);
    await expect(secondCard).toHaveAttribute("data-status", "queued");
    disconnected = true;
    await context.setOffline(true);
    for (const socket of sockets.splice(0)) socket.close();
    await expect(page.locator(".conn-status.on")).toHaveCount(0);
    const cancelled = await request.post(`${API}/wiki/jobs/${second.id}/cancel`, {
      headers, data: { expected_attempt: 0, expected_vault_id: scope.vault_id },
    });
    expect(cancelled.ok(), await cancelled.text()).toBeTruthy();
    await settled(second.id);
    disconnected = false;
    await context.setOffline(false);
    await expect(page.locator(".conn-status.on")).toBeVisible();
    await expect(secondCard).toHaveAttribute("data-status", "cancelled");

    await page.reload();
    await openSession(page, session.name);
    await expect(page.locator(`[data-wiki-job="${first.id}"]`)).toHaveAttribute("data-status", "cancelled");
    await expect(page.locator(`[data-wiki-job="${second.id}"]`)).toHaveAttribute("data-status", "cancelled");
    expect((await request.post(`${API}/sessions/${session.id}/archive?replace=false`, { headers })).ok()).toBeTruthy();
    const archived = await request.get(`${API}/sessions/${session.id}/wiki-jobs`, { headers });
    expect(archived.ok()).toBeTruthy();
    const persisted = await archived.json();
    expect(persisted).toHaveLength(2);
    for (const value of persisted) {
      expect(value).toMatchObject({ origin_request_id: scope.request_id, status: "cancelled", settlement_phase: "confirmed" });
    }
    const detail = await (await request.get(`${API}/sessions/${session.id}`, { headers })).json();
    expect(detail.messages).toHaveLength(1);
    expect(detail.messages[0]).toMatchObject({ role: "system", type: "delivery_notice" });
    expect(detail.messages[0].content).toContain("原请求的执行约束无法核实");
    await restoreSession(request, API, session.id, headers);
    await page.reload();
    await openSession(page, session.name);
    await expect(page.locator("[data-wiki-job]")).toHaveCount(2);
  } finally {
    disconnected = false;
    await context.setOffline(false);
    for (const job of jobs) {
      await request.post(`${API}/wiki/jobs/${job}/cancel`, { headers });
    }
    expect((await request.delete(fixture, { headers })).ok()).toBeTruthy();
    await request.delete(`${API}/sessions/${session.id}`, { headers });
  }
});

for (const [phase, recovery] of [["body", "timeout"], ["headers", "reconnect"], ["cancel-headers", "timeout"]] as const) {
  test(`Wiki accepted control survives stalled ${phase} and recovers by ${recovery}`, async ({ page, request }) => {
    const created = await request.post(`${API}/sessions`, {
      headers, data: { agent_id: await systemAgentId(request, `${API}/sessions`, headers), name: `Wiki ${phase} ${recovery}` },
    });
    expect(created.ok()).toBeTruthy();
    const session = await created.json();
    const fixture = `${API}/_e2e/wiki-cards/${session.id}`;
    const prepared = await request.post(fixture, { headers });
    expect(prepared.ok(), await prepared.text()).toBeTruthy();
    const scope = await prepared.json();
    let jobId: string | undefined;
    const sockets: WebSocketRoute[] = [];
    const readsOnConnection: number[] = [];
    let posts = 0;
    const isCards = (url: string) => new URL(url).pathname === `/api/sessions/${session.id}/wiki-jobs`;
    await page.routeWebSocket(/\/ws(?:\?|$)/, (socket) => { sockets.push(socket); socket.connectToServer(); });
    page.on("request", (value) => {
      if (isCards(value.url())) readsOnConnection.push(sockets.length);
      if (jobId && value.url().endsWith(`/wiki/jobs/${jobId}/cancel`) && value.method() === "POST") posts++;
    });
    try {
      const submitted = await request.post(`${API}/wiki/maintain`, {
        headers: { Authorization: `Bearer ${scope.token}` },
        data: { idempotency_key: `${phase}-${recovery}`, paths: ["note.md"], scope: "HTTP recovery evidence" },
      });
      expect(submitted.ok(), await submitted.text()).toBeTruthy();
      jobId = (await submitted.json()).id;
      expect((await request.post(`${fixture}/deliver`, { headers })).ok()).toBeTruthy();
      await openAsCurrentAccount(page);
      await openSession(page, session.name);
      const card = page.locator(`[data-wiki-job="${jobId}"]`);
      await expect(card).toHaveAttribute("data-status", "queued");
      await page.waitForLoadState("networkidle");
      const generation = (await (await request.get(`${API}/sessions/${session.id}`, { headers })).json()).dispatch_state.generation;
      expect(typeof generation).toBe("string");
      await page.clock.install();
      expect((await request.post(`${fixture}/read-fault`, { headers, data: { phase, job_id: jobId } })).ok()).toBeTruthy();
      const entered = () => expect.poll(async () => (await (await request.get(`${fixture}/read-fault`, { headers })).json()).entered).toBe(phase);
      if (phase === "cancel-headers") {
        const cancel = card.getByRole("button", { name: "Cancel maintenance" });
        const sent = page.waitForRequest((value) => value.url().endsWith(`/wiki/jobs/${jobId}/cancel`));
        await cancel.click();
        const original = await sent;
        expect(original.postDataJSON()).toEqual({
          expected_attempt: 0, expected_vault_id: scope.vault_id, operation_id: expect.stringMatching(/^[a-f\d-]{36}$/),
        });
        await entered();
        await expect(cancel).toBeDisabled();
        await page.clock.fastForward(30_001);
        await expect(card.getByText(/Acceptance is unconfirmed/)).toBeVisible();
        await expect(cancel).toBeEnabled();
        const check = page.waitForRequest((value) => isCards(value.url()) && value.method() === "GET");
        await card.getByRole("button", { name: "Check task state" }).click();
        await check;
        await expect(card).toHaveAttribute("data-status", "cancelled");
        await expect(card.getByText(/Acceptance is unconfirmed/)).toBeVisible();
        expect(posts).toBe(1);
        const accepted = page.waitForResponse((value) => value.request() === original);
        const confirm = page.waitForRequest((value) => isCards(value.url()) && value.method() === "GET");
        expect((await request.post(`${fixture}/read-fault`, { headers, data: { phase: null } })).ok()).toBeTruthy();
        expect((await accepted).status()).toBe(200);
        await confirm;
        await expect(card.getByText("Cancellation request accepted for attempt 0.")).toBeVisible();
        await expect(page.getByRole("button", { name: "Refresh task state" })).toHaveCount(0);
        expect(posts).toBe(1);
        return;
      }
      const bodyHeaders = phase === "body" ? page.waitForResponse((value) => isCards(value.url()), { timeout: 5_000 }) : null;
      const accepted = page.waitForResponse((value) => value.url().endsWith(`/wiki/jobs/${jobId}/cancel`));
      await card.getByRole("button", { name: "Cancel maintenance" }).click();
      const response = await accepted;
      expect(response.ok()).toBeTruthy();
      expect(response.request().postDataJSON()).toEqual({
        expected_attempt: 0, expected_vault_id: scope.vault_id, operation_id: expect.stringMatching(/^[a-f\d-]{36}$/),
      });
      await expect(card.getByText("Cancellation request accepted for attempt 0.")).toBeVisible();
      await entered();
      if (bodyHeaders) {
        // Browser received actual HTTP 200 headers, but response.json() is
        // has only one byte; the outer ASGI barrier holds the rest of JSON.
        expect((await bodyHeaders).status()).toBe(200);
      }
      await expect(card).toHaveAttribute("data-status", "queued");
      const before = readsOnConnection.length;
      if (recovery === "timeout") {
        await page.clock.fastForward(30_001);
        await expect(page.getByText(/State refresh failed:.*timed out/)).toBeVisible();
        await expect(card.getByText("Cancellation request accepted for attempt 0.")).toBeVisible();
        await page.getByRole("button", { name: "Refresh task state" }).click();
      } else {
        sockets.at(-1)!.close();
        await expect(page.locator(".conn-status.on")).toHaveCount(0);
        await page.clock.fastForward(3_001);
        await expect(page.locator(".conn-status.on")).toBeVisible();
        await expect.poll(() => readsOnConnection.some((connection) => connection >= 2)).toBe(true);
      }
      await expect(card).toHaveAttribute("data-status", "cancelled");
      expect(readsOnConnection.length).toBeGreaterThan(before);
      expect((await (await request.get(`${API}/sessions/${session.id}`, { headers })).json()).dispatch_state.generation).toBe(generation);
      expect(posts).toBe(1);
      expect((await (await request.get(`${API}/wiki/jobs/${jobId}`, { headers })).json()).status).toBe("cancelled");
      // Release the original held response only after its replacement won.
      expect((await request.post(`${fixture}/read-fault`, { headers, data: { phase: null } })).ok()).toBeTruthy();
      await expect(card).toHaveAttribute("data-status", "cancelled");
      await expect(card.getByText("Cancellation request accepted for attempt 0.")).toBeVisible();
      expect(posts).toBe(1);
    } finally {
      await request.post(`${fixture}/read-fault`, { headers, data: { phase: null } });
      if (jobId) await request.post(`${API}/wiki/jobs/${jobId}/cancel`, { headers });
      expect((await request.delete(fixture, { headers })).ok()).toBeTruthy();
      await request.delete(`${API}/sessions/${session.id}`, { headers });
    }
  });
}
