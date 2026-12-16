import { readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import type { components } from "../src/api/contracts";
import { accountToken, enterAccountCredentials } from "./current-account";
import { systemAgentId } from "./system-agent";
import { test, expect, type Page, type APIRequestContext } from "./test";

const sessions = "http://localhost:8765/api/sessions";
type Submission = components["schemas"]["ClientSubmissionStatus"];

async function openChat(page: Page, request: APIRequestContext, backend: "codex" | "antigravity-cli") {
  const headers = { Authorization: `Bearer ${accountToken()}` };
  const name = `Steering ${backend} ${Date.now()}`;
  const created = await request.post(sessions, { headers, data: {
    agent_id: await systemAgentId(request, sessions, headers), name, backend,
    model: backend === "codex" ? "fixture-steering" : undefined,
  } });
  expect(created.status()).toBe(201);
  const session: { id: string; working_dir: string } = await created.json();
  const sent: string[] = [];
  page.on("websocket", socket => socket.on("framesent", ({ payload }) => {
    const frame = JSON.parse(String(payload));
    if (frame.type === "send_message" && frame.session_id === session.id) sent.push(frame.client_request_id);
  }));
  await page.goto("/");
  await enterAccountCredentials(page);
  await page.locator(".agent-item", { hasText: "Octo" }).click();
  await page.locator(".session-item", { hasText: name }).click();
  await expect(page.locator(".conn-status.on")).toBeVisible();
  const composer = page.locator(".chat-input-bar");
  const input = composer.locator("textarea");
  async function send(message: string, action: string) {
    await input.fill(message);
    const index = sent.length;
    await composer.getByRole("button", { name: action, exact: true }).click();
    await expect.poll(() => sent.length).toBe(index + 1);
    const url = `${sessions}/${session.id}/submissions/${sent[index]}`;
    const lookup = async (): Promise<Submission> => {
      const response = await request.get(url, { headers });
      expect(response.ok()).toBeTruthy();
      return response.json();
    };
    await expect.poll(async () => (await request.get(url, { headers })).status()).toBe(200);
    return lookup;
  }
  const file = (filename: string) => path.join(session.working_dir, filename);
  const readFrames = async (filename: string) =>
    (await readFile(file(filename), "utf8")).trim().split("\n").map(line => JSON.parse(line));
  return { send, composer, input, file, readFrames };
}

test("Codex composer sends an ordinary Wiki query to the active root and queues maintenance", async ({ page, request }) => {
  const { send, composer, input, file, readFrames } = await openChat(page, request, "codex");
  const opening = await send("Wait for the helper", "Send message");
  await expect(composer.getByRole("status")).toHaveText("Send to the running turn");
  const maintenance = "/wiki maintain Library/a.md";
  for (const [draft, reason] of [[maintenance, "Queue as a separate Wiki request."], ["/compact", "Queue compaction."]]) {
    await input.fill(draft);
    await expect(composer.getByRole("button", { name: "Queue message" })).toBeVisible();
    await expect(composer.getByText(reason, { exact: true })).toBeVisible();
  }
  const query = "/wiki 查询相关文章";
  const correction = await send(query, "Send to running turn");
  const notice = page.getByLabel("Saved inputs");
  await expect(notice).toContainText("Added to active turn · acceptance pending");
  await expect(notice).toContainText(query);
  await expect(page.locator(".msg-steered-marker")).toHaveCount(0);
  const pending = await correction();
  expect(pending.disposition).toBe("steered");
  expect(pending.execution.execution_owner_request_id).toBe((await opening()).request_id);
  await expect.poll(async () => (await correction()).execution.native_inputs?.[0]?.state).toBe("unknown");
  const wire = "native-steers.jsonl";
  await expect(async () => {
    expect(await readFrames(wire)).toMatchObject([{ method: "turn/steer", params: {
      threadId: "exact-native-thread", expectedTurnId: "turn-1", clientUserMessageId: pending.request_id,
      input: [{ type: "text", text: query }],
    } }]);
  }).toPass({ timeout: 5000 });
  await writeFile(file("native-release-ack"), "");
  await expect.poll(async () => (await correction()).execution.native_inputs).toMatchObject([{
    state: "accepted", acceptance_source: "steer_response", input_id: pending.request_id,
    rpc_id: (await readFrames(wire))[0].id,
  }]);
  await expect(notice).toHaveCount(0);
  await expect(page.locator(".msg-steered-marker")).toContainText("processing unconfirmed");
  const queued = await send(maintenance, "Queue message");
  await expect(page.getByLabel("Queued messages")).toContainText(maintenance);
  expect((await queued()).disposition).toBe("accepted");
  await composer.getByRole("button", { name: "Stop", exact: true }).click();
  await expect(page.getByText("Paused · 1 pending")).toBeVisible();
  expect((await queued()).execution.state).toBe("pending");
  expect(await readFrames(wire)).toHaveLength(1);
});

test("AGY composer steers the original invocation on both new and resumed connections", async ({ page, request }) => {
  const { send, composer, file, readFrames } = await openChat(page, request, "antigravity-cli");
  await writeFile(file("fixture-agent-version"), "1.5.31");
  const expected = [];
  for (const round of [0, 1]) {
    const goal = "fixture steer during invocation";
    const marker = `Include marker ${round}`;
    const opening = await send(goal, "Send message");
    await expect(composer.getByRole("status")).toHaveText("Send to the running turn");
    const correction = await send(marker, "Send to running turn");
    await expect(page.getByText(`Applied: ${marker}`, { exact: true })).toBeVisible();
    await expect(page.locator(".msg-steered-marker")).toHaveCount(round + 1);
    await expect(composer.getByRole("button", { name: "Send message" })).toBeVisible();
    const first = await opening();
    const added = await correction();
    expect(added.disposition).toBe("steered");
    for (const [prompt, saved] of [[goal, first], [marker, added]] as const) {
      expect(saved.execution.execution_owner_request_id).toBe(first.request_id);
      expect(saved.execution.native_inputs).toMatchObject([{
        transport: "antigravity-acp", input_id: saved.request_id, stop_reason: "end_turn",
      }]);
      expected.push({ prompt, rpc: saved.execution.native_inputs?.[0].rpc_id });
    }
  }
  const frames = await readFrames("agy-wire.jsonl");
  expect(frames.map(frame => frame.method).filter(method => ["session/new", "session/resume"].includes(method)))
    .toEqual(["session/new", "session/resume"]);
  expect(frames.filter(frame => "prompt" in frame).map(({ prompt, rpc }) => ({ prompt, rpc }))).toEqual(expected);
});
