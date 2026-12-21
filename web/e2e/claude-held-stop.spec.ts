import { accountToken, enterAccountCredentials } from "./current-account";
import { expect, test } from "./test";

for (const action of ["button", "Escape"]) {
  test(`Claude held work after a reload stops once via ${action}`, async ({ page, request }) => {
    const sent: Record<string, unknown>[] = [];
    const received: Record<string, unknown>[] = [];
    page.on("websocket", socket => {
      if (new URL(socket.url()).pathname !== "/ws") return;
      socket.on("framesent", frame => sent.push(JSON.parse(frame.payload.toString())));
      socket.on("framereceived", frame => received.push(JSON.parse(frame.payload.toString())));
    });
    await page.goto("/");
    await enterAccountCredentials(page);
    const name = `Held Claude ${action}`;
    await page.getByRole("button", { name: "New session for Octo", exact: true }).click();
    await page.locator(".btn-session-advanced").click();
    await page.locator(".session-backend-select").selectOption("claude-code");
    await page.locator('.session-create input[placeholder="Session name"]').fill(name);
    const [response] = await Promise.all([
      page.waitForResponse(r => /\/api\/agents\/[^/]+\/sessions$/.test(r.url()) && r.request().method() === "POST"),
      page.locator("button.btn-create").click(),
    ]);
    expect(response.status()).toBe(201);
    const session = await response.json();
    const path = `/api/sessions/${session.id}`;
    const headers = { Authorization: `Bearer ${accountToken()}` };
    const detail = async () => {
      const read = await request.get(`http://localhost:8765${path}`, { headers });
      expect(read.ok()).toBeTruthy();
      return read.json();
    };
    const scope = page.getByText(/ends remaining Claude work/);
    await page.locator(".chat-input-bar textarea").fill("fixture Claude children");
    await page.locator("button.btn-send").click();
    await expect(scope).toBeVisible();
    await page.reload();
    const restored = page.waitForResponse(r => new URL(r.url()).pathname === path && r.request().method() === "GET");
    const row = page.locator(".session-item", { hasText: name });
    if (!await row.isVisible()) await page.locator(".agent-item", { hasText: "Octo" }).click();
    await row.click();
    const before = await (await restored).json();
    const { generation, stop_target } = before.dispatch_state;
    expect(stop_target.kind).toBe("claude_host");
    expect(before.dispatch_state.input_action).toBe("send");
    const statuses = (cards: { status: string }[]) => cards.map(card => card.status).sort();
    expect(statuses(before.subagents)).toEqual(["completed", ...Array(4).fill("running")]);
    await expect(page.locator(".conn-status.on")).toBeVisible();
    await expect(scope).toBeVisible();
    if (action === "button") await page.getByRole("button", { name: "Stop", exact: true }).click();
    else await page.keyboard.press("Escape");
    await expect(scope).toHaveCount(0);
    await page.keyboard.press("Escape");
    const receipts = () => received.filter(frame => frame.type === "command_receipt" && frame.operation === "interrupt");
    await expect.poll(receipts).toEqual([expect.objectContaining({ accepted: true })]);
    await expect.poll(async () => statuses((await detail()).subagents)).toEqual(["completed", ...Array(4).fill("interrupted")]);
    const after = await detail();
    expect(after.dispatch_state.paused).toBe(true);
    expect(after.dispatch_state.stop_target).toBeFalsy();
    expect(after.archived).toBe(false);
    expect(after.next_message_seq).toBe(before.next_message_seq);
    expect(sent.filter(frame => frame.type === "interrupt")).toMatchObject([{
      session_id: session.id, generation, stop_target, client_command_id: receipts()[0].client_command_id,
    }]);
  });
}
