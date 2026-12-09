import { accountToken, enterAccountCredentials } from "./current-account";
import { expect, test, type Page } from "./test";
import { systemAgentId } from "./system-agent";

test("real idle Stop and Resume synchronize dispatch pause across browser clients", async ({ page, context, request }) => {
  const api = "http://localhost:8765/api";
  const headers = { Authorization: `Bearer ${accountToken()}` };
  const created = await request.post(`${api}/sessions`, {
    headers, data: { agent_id: await systemAgentId(request, `${api}/sessions`, headers), name: `Idle remote dispatch ${Date.now()}`, backend: "codex" },
  });
  expect(created.ok()).toBeTruthy();
  const session = await created.json();
  const observer = await context.newPage();
  const openSession = async (client: Page) => {
    await client.goto("/");
    if (!await client.evaluate(() => localStorage.getItem("octopus_token"))) await enterAccountCredentials(client);
    await client.locator(".agent-item", { hasText: "Octo" }).click();
    await client.locator(".session-item", { hasText: session.name }).click();
    await expect(client.locator(".conn-status.on")).toBeVisible();
  };
  try {
    await openSession(page);
    await openSession(observer);
    const current = await request.get(`${api}/sessions/${session.id}`, { headers });
    expect(current.ok()).toBeTruthy();
    const snapshot = (await current.json()).dispatch_state;
    expect(snapshot.active_request_id).toBeNull();
    await page.evaluate(({ sessionId, snapshot }) => new Promise<void>((resolve, reject) => {
      const socket = new WebSocket(`${location.protocol === "https:" ? "wss:" : "ws:"}//${location.host}/ws?token=${encodeURIComponent(localStorage.getItem("octopus_token") ?? "")}`);
      const probe = { socket, frames: [] as Record<string, unknown>[] };
      (window as unknown as { dispatchProbe: typeof probe }).dispatchProbe = probe;
      socket.onmessage = (event) => probe.frames.push(JSON.parse(event.data));
      socket.onerror = () => reject(new Error("Dispatch probe connection failed"));
      socket.onopen = () => {
        socket.send(JSON.stringify({ type: "interrupt", session_id: sessionId,
          client_command_id: crypto.randomUUID(), request_id: null, attempt_id: null,
          generation: snapshot.generation, revision: snapshot.revision }));
        resolve();
      };
    }), { sessionId: session.id, snapshot });
    await expect(page.getByText("Paused · 0 pending")).toBeVisible();
    await expect(observer.getByText("Paused · 0 pending")).toBeVisible();
    const readPause = async () => {
      const response = await request.get(`${api}/sessions/${session.id}`, { headers });
      expect(response.ok()).toBeTruthy();
      return (await response.json()).dispatch_state.paused;
    };
    await expect.poll(readPause).toBe(true);
    await page.getByRole("button", { name: "Resume processing" }).click();
    await expect.poll(readPause).toBe(false);
    await expect(page.getByText("Paused · 0 pending")).toHaveCount(0);
    await expect(observer.getByText("Paused · 0 pending")).toHaveCount(0);
    await expect.poll(() => page.evaluate((sessionId: string) => {
      const probe = (window as unknown as { dispatchProbe: { frames: Record<string, unknown>[] } }).dispatchProbe;
      return probe.frames.filter((frame) => frame.type === "dispatch_state" && frame.session_id === sessionId)
        .map((frame) => (frame.dispatch_state as { paused: boolean }).paused);
    }, session.id)).toEqual([true, false]);
  } finally {
    await page.evaluate(() => {
      (window as unknown as { dispatchProbe?: { socket: WebSocket } }).dispatchProbe?.socket.close();
    }).catch(() => {});
    await observer.close();
    await request.delete(`${api}/sessions/${session.id}`, { headers });
  }
});
