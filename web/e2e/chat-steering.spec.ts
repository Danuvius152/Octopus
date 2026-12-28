import { readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import type { components } from "../src/api/contracts";
import { accountToken, enterAccountCredentials } from "./current-account";
import { inspectComposer } from "./composer-action";
import { systemAgentId } from "./system-agent";
import { test, expect, type Page, type APIRequestContext } from "./test";

const sessions = "http://localhost:8765/api/sessions";
type Submission = components["schemas"]["ClientSubmissionStatus"];

async function openChat(page: Page, request: APIRequestContext, backend: "codex" | "antigravity-cli" | "claude-code", model?: string) {
  const headers = { Authorization: `Bearer ${accountToken()}` };
  const name = `Steering ${backend} ${Date.now()}`;
  const created = await request.post(sessions, { headers, data: {
    agent_id: await systemAgentId(request, sessions, headers), name, backend,
    model,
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
  return { name, send, sent, composer, input, file, readFrames, headers, url: `${sessions}/${session.id}` };
}

for (const [backend, summary, tools] of [
  ["codex", "Ran 4 commands", ["Bash", "Bash", "Bash", "Bash"]],
  ["claude-code", "Read 1 · Listed 1 · Searched 1", ["Read", "Glob", "Grep"]],
  ["antigravity-cli", "Read 1 · Searched 1", ["read_file", "search_file"]],
] as const) {
  test(`native ${backend} steps fold live and reopen on the original request`, async ({ page, request }) => {
    const frames: { type: string; session_id: string; seq: number }[] = [];
    page.on("websocket", socket => {
      if (new URL(socket.url()).pathname === "/ws") {
        socket.on("framereceived", frame => frames.push(JSON.parse(frame.payload.toString())));
      }
    });
    const { name, send, url } = await openChat(page, request, backend);
    const path = new URL(url).pathname;
    const refreshes: string[] = [];
    page.on("request", req => {
      if (req.method() === "GET" && new URL(req.url()).pathname === path) refreshes.push(req.url());
    });
    const lookup = await send("fixture fold steps", "Send message");
    await expect.poll(async () => (await lookup()).execution.state).toBe("done");
    const { request_id, session_id, outcome } = await lookup();
    expect(outcome).toMatchObject({ request_id, status: "success", recording_integrity: "complete" });
    const events = (type: string) => frames.filter(f => f.session_id === session_id && f.type === type);
    await expect.poll(() => events("result")).toMatchObject([{ request_id }]);
    const hidden = events("hidden_record");
    const acp = backend === "antigravity-cli";
    expect(hidden).toHaveLength(tools.length - 1);
    for (const [i, proof] of hidden.entries()) {
      expect(proof).toEqual({ type: "hidden_record", session_id, seq: expect.any(Number),
        record_type: acp ? "tool_progress" : "thinking", role: acp ? "tool" : "assistant" });
      expect(proof.seq).toBeGreaterThan(events("tool_result")[i].seq);
      expect(proof.seq).toBeLessThan(events("tool_use")[i + 1].seq);
    }
    const checkGroup = async () => {
      const group = page.getByRole("button", { name: summary });
      await expect(group).toHaveAttribute("aria-expanded", "false");
      await group.click();
      const members = page.locator(".chat-messages .step-heading.tool-header");
      await expect(members).toHaveCount(tools.length);
      for (const [i, tool] of tools.entries()) {
        const member = members.nth(i);
        await expect(member).toContainText(tool);
        await member.click();
        await expect(member.locator("..")).toContainText(`Passage ${i}`);
      }
    };
    await checkGroup();
    expect(refreshes).toEqual([]);
    await page.reload();
    const row = page.locator(".session-item", { hasText: name });
    if (!await row.isVisible()) await page.locator(".agent-item", { hasText: "Octo" }).click();
    const restored = page.waitForResponse(r => new URL(r.url()).pathname === path && r.request().method() === "GET");
    await row.click();
    const { messages } = await (await restored).json() as components["schemas"]["BrowserSessionDetail"];
    expect(messages.filter(m => m.type === "result")).toMatchObject([{ content: { request_id, status: "success" } }]);
    expect(messages.filter(m => m.type === "tool_use")).toMatchObject(tools.map((tool_name, i) => ({
      tool_name, seq: events("tool_use")[i].seq, runtime_metadata: { request_id },
    })));
    expect(messages.filter(m => m.type === (acp ? "tool_progress" : "thinking")).map(m => m.seq))
      .toEqual(hidden.map(f => f.seq));
    await checkGroup();
  });
}

const touchTest = test.extend({ hasTouch: true });
touchTest("Codex composer sends an ordinary Wiki query to the active root and queues maintenance", async ({ page, request }) => {
  const { send, sent, composer, input, file, readFrames } = await openChat(page, request, "codex", "fixture-steering");
  await inspectComposer(page, "Send message", "Send a message…", "Send message");
  expect(sent).toHaveLength(0);
  const opening = await send("Wait for the helper", "Send message");
  await inspectComposer(page, "Send to running turn", "Send to the running turn…", "Send to the running turn");
  const maintenance = "/wiki maintain Library/a.md";
  for (const [draft, reason] of [[maintenance, "Queue as a separate Wiki request."], ["/compact", "Queue compaction."]]) {
    await input.fill(draft);
    const queue = composer.getByRole("button", { name: "Queue message" });
    await expect(queue).toHaveAttribute("title", reason);
    await expect(composer.getByText(reason, { exact: true })).toHaveCount(0);
    await queue.hover();
    await expect(composer.getByRole("tooltip")).toHaveText(reason);
    await expect(input).toHaveValue(draft);
    await input.hover();
    await expect(composer.getByRole("tooltip")).toHaveCount(0);
  }
  await composer.getByRole("button", { name: "Send action details" }).tap();
  await expect(composer.getByRole("tooltip")).toHaveText("Queue compaction.");
  await composer.getByRole("option", { name: /\/compact/ }).tap();
  await expect(input).toHaveValue("/compact ");
  await expect(composer.getByRole("tooltip")).toHaveCount(0);
  expect(sent).toHaveLength(1);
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
    await expect(composer.getByRole("button", { name: "Send to running turn" })).toHaveAttribute("title", "Send to the running turn");
    await expect(composer.getByText("Send to the running turn", { exact: true })).toHaveCount(0);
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

test("AGY reload checks a lost steer receipt without resending the correction", async ({ page, request }) => {
  const requests: string[] = [];
  const withheld: string[] = [];
  await page.routeWebSocket(/\/ws(?:\?|$)/, socket => {
    const server = socket.connectToServer();
    socket.onMessage(message => {
      const frame = JSON.parse(String(message));
      if (frame.type === "send_message") requests.push(frame.client_request_id);
      server.send(message);
    });
    server.onMessage(message => {
      const frame = JSON.parse(String(message));
      if (frame.type === "submission" && frame.accepted && requests.includes(frame.client_request_id)) {
        withheld.push(frame.client_request_id);
      } else socket.send(message);
    });
  });
  const { name, composer, input, file, readFrames, url } = await openChat(page, request, "antigravity-cli");
  await writeFile(file("fixture-agent-version"), "1.5.31");
  const goal = "fixture steer during invocation";
  const correction = "Keep the original correction ID";
  const check = page.getByRole("button", { name: "Retry admission confirmation" });
  async function reloadAndCheck(text: string, count: number): Promise<Submission> {
    await expect.poll(() => withheld.length).toBe(count);
    expect(withheld).toEqual(requests);
    const original = withheld[count - 1];
    await expect(input).toHaveValue(text);
    await page.reload();
    const agent = page.locator(".agent-item", { hasText: "Octo" });
    await expect(agent).toBeVisible();
    const row = page.locator(".session-item", { hasText: name });
    if (!(await row.isVisible())) await agent.click();
    await row.click();
    await expect(page.locator(".conn-status.on")).toBeVisible();
    await expect(input).toHaveValue(text);
    await input.press("Enter");
    const query = page.waitForResponse(response => response.request().method() === "GET" &&
      response.url().endsWith(new URL(url).pathname + "/submission?client_id=" + original));
    await check.click();
    const receipt: Submission = await (await query).json();
    expect(receipt).toMatchObject({ client_request_id: original, accepted: true });
    expect(requests).toHaveLength(count);
    return receipt;
  }
  await input.fill(goal);
  await composer.getByRole("button", { name: "Send message", exact: true }).click();
  const steer = composer.getByRole("button", { name: "Send to running turn" });
  await expect(steer).toBeVisible();
  const opening = await reloadAndCheck(goal, 1);
  expect(opening.execution.state).toBe("running");
  await expect(input).toHaveValue("");
  await expect(check).toHaveCount(0);
  await input.fill(correction);
  await steer.click();
  await expect(page.getByText("Applied: " + correction, { exact: true })).toBeVisible();
  await expect(composer.getByRole("button", { name: "Send message", exact: true })).toBeVisible();
  const receipt = await reloadAndCheck(correction, 2);
  expect(receipt).toMatchObject({ disposition: "steered", state: "unknown",
    execution: { state: "unknown", delivery_state: "unknown", execution_owner_request_id: opening.request_id } });
  await expect(check).toBeVisible();
  await expect(input).toHaveValue(correction);
  await input.press("Enter");
  expect(requests).toHaveLength(2);
  expect((await readFrames("agy-wire.jsonl")).filter(row => "prompt" in row).map(row => row.prompt)).toEqual([goal, correction]);
});

test("AGY composer queues a correction behind an admitted delegation result", async ({ page, request }) => {
  const { send, composer, input, file, readFrames, url, headers } = await openChat(page, request, "antigravity-cli");
  await writeFile(file("fixture-agent-version"), "1.5.31");
  await writeFile(file("fixture-agent-name"), "Antigravity ACP Server");
  const helper = "Queue helper";
  const agent = await request.post(new URL("agents", sessions).href, { headers,
    data: { name: helper, backend: "antigravity-cli" } });
  expect(agent.status()).toBe(201);
  const goal = "fixture wait for queued return";
  const opening = await send(goal, "Send message");
  const queue = composer.getByRole("button", { name: "Queue message" });
  const hint = "Queue behind an earlier delegation result.";
  const marker = "Correction after the delegation result";
  const brief = "Fixture queue review";
  const prompts = async () => (await readFrames("agy-wire.jsonl")).filter(frame => "prompt" in frame);
  try {
    await expect(composer.getByRole("button", { name: "Send to running turn" })).toBeVisible();
    const review = await request.post(`${url}/delegations`, { headers, data: { agent_name: helper, request: brief } });
    expect(review.status()).toBe(201);
    const { work_id, delegation_id } = await review.json();
    await expect(queue).toHaveAttribute("title", hint, { timeout: 12000 });
    await expect(queue).toBeDisabled();
    await composer.getByRole("button", { name: "Send action details" }).click();
    await expect(composer.getByRole("tooltip")).toHaveText(hint);
    const result = async (): Promise<Submission> =>
      (await request.get(`${url}/submissions/delegation:agent-terminal:${work_id}`, { headers })).json();
    const correction = await send(marker, "Queue message");
    await expect(input).toHaveValue("");
    await input.fill("Unsent draft");
    const detail = await (await request.get(url, { headers })).json();
    const receipts = [await result(), await correction()];
    expect(receipts.map(row => row.disposition)).toEqual(["accepted", "accepted"]);
    expect(detail.dispatch_state).toMatchObject({ input_action: "queued", input_reason: "earlier_delegation",
      items: receipts.map(row => ({ request_id: row.request_id })) });
    // The child shares the workspace. Its brief also appears in the parent's return context.
    const before = await prompts();
    expect(before.map(row => row.prompt)).toEqual([goal, expect.stringContaining(brief)]);
    await writeFile(file("release-steering"), "");
    await expect.poll(async () => (await correction()).execution.state, { timeout: 15000 }).toBe("done");
    const wire = await prompts();
    const reply = `[agent-reply:${helper} delegation=${delegation_id}]\nFixture applied`;
    expect(wire).toEqual([
      ...before,
      expect.objectContaining({ prompt: expect.stringContaining(reply) }),
      expect.objectContaining({ prompt: marker }),
    ]);
    expect(new Set(wire.map(row => row.pid)).size).toBe(4);
    const [root, , returned, corrected] = wire;
    for (const [frame, row] of [
      [root, await opening()], [returned, await result()], [corrected, await correction()],
    ] as const) {
      expect(row.execution.execution_owner_request_id).toBe(row.request_id);
      expect(row.execution.native_inputs).toMatchObject([{
        input_id: row.request_id, rpc_id: frame.rpc, stop_reason: "end_turn",
      }]);
    }
    await expect(input).toHaveValue("Unsent draft");
    await expect(page.locator(".msg-steered-marker")).toHaveCount(0);
  } finally {
    await writeFile(file("release-steering"), "");
  }
});
