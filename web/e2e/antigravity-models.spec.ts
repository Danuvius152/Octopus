import { mkdir, rm, writeFile } from "node:fs/promises";
import path from "node:path";
import type { DispatchState } from "../src/lib/sessionDispatch";
import { test, expect, type Page, type WebSocketRoute } from "./test";
import { accountToken, enterAccountCredentials } from "./current-account";
import { inspectComposer } from "./composer-action";

const hostSignIn = "Run agy as the account that runs the Octopus service to sign in.";

async function createAntigravitySession(page: Page, name: string, agentName = "Octo") {
  await page.getByRole("button", { name: `New session for ${agentName}`, exact: true }).click();
  await page.locator(".btn-session-advanced").click();
  const engine = page.locator(".session-backend-select");
  await expect(engine.getByRole("option")).toContainText(["Claude Code", "Codex", "Antigravity"]);
  await engine.selectOption("antigravity-cli");
  await expect(page.getByText(hostSignIn, { exact: true })).toBeVisible();
  await expect(page.locator(".session-credential-select")).toHaveCount(0);
  await page.locator('.session-create input[placeholder="Session name"]').fill(name);
  const [created] = await Promise.all([
    page.waitForResponse((response) => /\/api\/agents\/[^/]+\/sessions$/.test(response.url())
      && response.request().method() === "POST"),
    page.locator("button.btn-create").click(),
  ]);
  expect(created.status()).toBe(201);
  const session: { id: string; backend: string; working_dir: string } = await created.json();
  expect(session.backend).toBe("antigravity-cli");
  await expect(page.locator(".chat-header .crumb-current")).toHaveText(name);
  return session;
}

test("Antigravity keeps live activity and Stop bound to the same attempt after reconnect", async ({ page }) => {
  const sockets: WebSocketRoute[] = [];
  const starts: { attempt_id: string; request_id: string }[] = [];
  const stops: unknown[] = [];
  await page.routeWebSocket(/\/ws(?:\?|$)/, (socket) => {
    sockets.push(socket);
    const server = socket.connectToServer();
    server.onMessage((payload) => {
      const frame = JSON.parse(payload.toString());
      if (frame.type === "attempt_started") starts.push(frame);
      socket.send(payload);
    });
    socket.onMessage((payload) => {
      const frame = JSON.parse(payload.toString());
      if (frame.type === "interrupt") stops.push(frame);
      server.send(payload);
    });
  });
  await page.goto("/");
  await enterAccountCredentials(page);
  const session = await createAntigravitySession(page, "Antigravity activity");
  const next = path.join(session.working_dir, "next-activity");
  try {
    await page.locator(".chat-input-bar textarea").fill("fixture root progress");
    await page.locator("button.btn-send").click();
    const last = page.getByRole("status").filter({ hasText: "Root session only" }).locator("time");
    await expect(last).toBeVisible();
    const first = await last.getAttribute("datetime");
    await writeFile(next, "");
    await expect(last).not.toHaveAttribute("datetime", first!);
    await expect(last).toBeVisible();
    const latest = await last.getAttribute("datetime");
    const restored = page.waitForResponse((response) =>
      new URL(response.url()).pathname === `/api/sessions/${session.id}` && response.request().method() === "GET");
    await sockets.at(-1)!.close({ code: 1012 });
    const detail = await (await restored).json();
    expect(starts).toHaveLength(1);
    const { request_id, attempt_id } = starts[0];
    expect(detail.active_attempt).toEqual({ request_id, attempt_id });
    expect(detail.dispatch_state.activity).toMatchObject({ attempt_id, last_activity_at: latest });
    await expect(last).toHaveAttribute("datetime", latest!);
    await page.getByRole("button", { name: "Stop", exact: true }).click();
    await expect(page.locator(".chat-header .status-idle")).toBeVisible();
    expect(stops).toEqual([expect.objectContaining({ request_id, attempt_id })]);
    await expect(page.locator(".msg-row:has(.result-badge)").getByText("Root session only").locator("time[datetime]"))
      .toHaveAttribute("datetime", latest!);
  } finally {
    await rm(next, { force: true });
  }
});

test("Antigravity uses model-specific controls and restores defaults on resume", async ({ page }) => {
  await page.goto("/");
  await enterAccountCredentials(page);
  const session = await createAntigravitySession(page, "Antigravity settings");
  const unavailable = path.join(session.working_dir, "auth-required");
  const settings = page.getByRole("button", { name: /Conversation settings: Antigravity/ });
  const picker = page.getByRole("dialog", { name: "Conversation settings" });
  const model = picker.getByLabel("Model", { exact: true });
  await writeFile(unavailable, "");
  try {
    await settings.click();
    await expect(model.getByRole("option", { name: /Fixture \(Light\).*verification pending/ })).toBeDisabled();
    await expect(picker.getByRole("button", { name: "Apply" })).toBeDisabled();
  } finally {
    await rm(unavailable, { force: true });
  }
  await picker.getByRole("button", { name: "Retry catalog" }).click();
  await model.selectOption("fixture-next");
  const effort = picker.getByLabel("Reasoning effort");
  await expect(effort.getByRole("option", { name: "Deep" })).toBeAttached();
  await effort.selectOption({ label: "Deep" });
  await picker.getByRole("button", { name: "Apply" }).click();
  await expect(settings).toHaveAccessibleName(/fixture-next.*Deep/);

  const composer = page.locator(".chat-input-bar textarea");
  await composer.fill("Use my override");
  await page.locator("button.btn-send").click();
  await expect(page.getByText("Fixture applied fixture-next / high.")).toBeVisible();
  await expect(page.locator(".chat-header .status-idle")).toBeVisible();
  await expect(page.getByRole("button", { name: /^Context remaining:/ })).toHaveCount(0);

  await settings.click();
  await model.selectOption("fixture-alt");
  await expect(effort.getByRole("option", { name: /high.*unavailable for this model/i })).toBeAttached();
  await model.selectOption("");
  await expect(effort.getByRole("option", { name: "Engine default (Light)", exact: true })).toBeAttached();
  await effort.selectOption("");
  await picker.getByRole("button", { name: "Apply" }).click();
  await expect(settings).toHaveAccessibleName(/Fixture.*Light/);
  await composer.fill("Restore the default");
  await page.locator("button.btn-send").click();
  await expect(page.getByText("Fixture applied fixture / low.")).toBeVisible();
});

test("Antigravity chat heading follows host effort on cold resume with the same native session", async ({ page, request }) => {
  await page.goto("/");
  await enterAccountCredentials(page);
  const session = await createAntigravitySession(page, "Antigravity host defaults");
  const settings = page.getByRole("button", { name: /Conversation settings: Antigravity/ });
  const composer = page.locator(".chat-input-bar textarea");
  const project = path.join(session.working_dir, ".gemini");
  const projectSettings = path.join(project, "settings.json");
  const effort = path.join(session.working_dir, "fixture-host-effort");
  const inspect = async () => {
    const response = await request.get(`http://localhost:8765/api/sessions/${session.id}`, {
      headers: { Authorization: `Bearer ${accountToken()}` },
    });
    expect(response.ok()).toBe(true);
    return response.json();
  };

  await composer.fill("Observe the original host settings");
  await page.getByRole("button", { name: "Send message", exact: true }).click();
  await expect(page.getByText("Fixture applied fixture / low.")).toBeVisible();
  await expect(page.locator(".chat-header .status-idle")).toBeVisible();
  await expect(settings).toHaveAccessibleName(/fixture.*(?:Light|low)/i);
  const before = await inspect();
  expect(before.claude_session_id).toBeTruthy();
  await mkdir(project, { recursive: true });
  try {
    await writeFile(effort, "high");
    await writeFile(projectSettings, "{}");
    await composer.fill("Resume with updated host settings");
    await page.getByRole("button", { name: "Send message", exact: true }).click();
    await expect(page.getByText("Fixture applied fixture / high.")).toBeVisible();
    await expect(page.locator(".chat-header .status-idle")).toBeVisible();
    const after = await inspect();
    expect(after.claude_session_id).toBe(before.claude_session_id);
    expect(after.configuration_version).toBe(before.configuration_version);
    await expect(settings).toHaveAccessibleName(/fixture.*(?:Deep|high)/i);
  } finally {
    await rm(projectSettings, { force: true });
    await rm(effort, { force: true });
  }
});

const touchTest = test.extend({ hasTouch: true });
touchTest("Antigravity uses host sign-in and keeps an unconfirmed input recoverable", async ({ page }) => {
  const sent: string[] = [];
  page.on("websocket", socket => socket.on("framesent", ({ payload }) => {
    const frame = JSON.parse(String(payload));
    if (frame.type === "send_message") sent.push(frame.client_request_id);
  }));
  const frames: {
    type: string;
    session_id?: string;
    request_id?: string;
    content?: unknown;
    terminal?: boolean;
    dispatch_state?: DispatchState;
  }[] = [];
  page.on("websocket", (socket) => socket.on("framereceived", ({ payload }) => {
    frames.push(JSON.parse(payload.toString()));
  }));
  await page.goto("/");
  await enterAccountCredentials(page);
  await page.locator(".btn-agent-add").click();
  await page.locator("#agent-name").fill("Host sign-in agent");
  const engines = page.getByRole("radiogroup", { name: "Default engine" });
  for (const engine of ["Claude Code", "Codex", "Antigravity"]) {
    await expect(engines.getByRole("radio", { name: new RegExp(engine) })).toBeEnabled();
  }
  await engines.getByRole("radio", { name: /Antigravity/ }).click();
  await expect(page.getByText(hostSignIn, { exact: true })).toBeVisible();
  await expect(page.locator("#agent-credential")).toHaveCount(0);
  await page.locator(".btn-agent-save").click();

  // Touch devices expose the new-session action only on expanded rows.
  await page.locator(".agent-item").getByText("Host sign-in agent", { exact: true }).tap();
  const session = await createAntigravitySession(page, "Antigravity input recovery", "Host sign-in agent");

  const composer = page.locator(".chat-input-bar textarea");
  const unavailable = path.join(session.working_dir, "auth-required");
  const send = async (content: string) => {
    await composer.fill(content);
    await page.getByRole("button", { name: "Send message", exact: true }).click();
  };
  await writeFile(unavailable, "");
  try {
    await send("Open a host conversation");
    await expect(page.getByText(/Sign in to Antigravity by running agy as the account/)).toBeVisible();
    await expect(page.locator(".chat-header .status-idle")).toBeVisible();
  } finally {
    await rm(unavailable, { force: true });
  }
  const originalInput = `fixture hold browser turn\n\n  ${"Keep this line exactly. ".repeat(12)}\nFinal line of the saved input.`;
  await send(originalInput);
  await expect(page.getByText("Waiting for browser Stop", { exact: true })).toBeVisible();
  await composer.fill("A follow-up");
  const steering = page.getByRole("button", { name: "Send to running turn" });
  await expect(steering).toHaveAttribute("title", "Send to the running turn");
  await steering.focus();
  const tooltip = page.locator(".chat-input-bar").getByRole("tooltip");
  await expect(tooltip).toHaveText("Send to the running turn");
  // Invalidate this connection while keeping the same draft and active request.
  const instructions = path.join(session.working_dir, "GEMINI.md");
  await writeFile(instructions, "Review the updated project instructions.", { flag: "wx" });
  try {
    const reason = "Queue because the running configuration changed.";
    await expect(tooltip).toHaveText(reason);
    await expect(steering).toHaveCount(0);
    await expect(composer).toHaveValue("A follow-up");
    await inspectComposer(page, "Queue message", "Send to queue, or press Esc to interrupt…", reason);
    expect(sent).toHaveLength(2);
    await composer.fill("A follow-up");
  } finally {
    await rm(instructions, { force: true });
  }
  await expect(composer).toHaveValue("A follow-up");
  await page.getByRole("button", { name: "Queue message" }).click();
  const queue = page.getByLabel("Queued messages", { exact: true });
  await expect(queue).toContainText("A follow-up");
  const followUp = () => frames.find((frame) =>
    frame.session_id === session.id && frame.type === "queued" && frame.content === "A follow-up");
  await expect.poll(() => followUp()?.request_id).toEqual(expect.any(String));
  expect(sent).toHaveLength(3);
  const queued = await page.request.get(`http://localhost:8765/api/sessions/${session.id}/submissions/${sent[2]}`, {
    headers: { Authorization: `Bearer ${accountToken()}` },
  });
  expect(queued.ok()).toBe(true);
  expect(await queued.json()).toMatchObject({
    request_id: followUp()!.request_id, client_request_id: sent[2], disposition: "accepted",
    execution: { state: "pending" },
  });
  await page.getByRole("button", { name: "Stop", exact: true }).click();
  await expect(queue).toContainText("Paused · 1 pending");

  const saved = page.getByRole("article").filter({ hasText: "fixture hold browser turn" });
  await expect(saved.getByText("Native input acceptance is unconfirmed.", { exact: false })).toBeVisible();
  await expect(saved).not.toContainText("Final line of the saved input.");
  await saved.getByRole("button", { name: "Review saved input" }).click();
  const detail = saved.locator("pre");
  await expect(detail).toBeVisible();
  await expect.poll(() => detail.textContent()).toBe(originalInput);

  const compactReceipt = page.waitForResponse((response) =>
    response.request().method() === "POST" && response.url().endsWith(`/sessions/${session.id}/submissions`));
  await writeFile(path.join(session.working_dir, "advertise-compact"), "");
  await send("/compact");
  const response = await compactReceipt;
  expect(response.ok()).toBe(true);
  const receipt = await response.json();
  expect(receipt).toMatchObject({ accepted: true, disposition: "accepted" });
  const { client_request_id: clientId } = response.request().postDataJSON();
  await expect.poll(async () => {
    const saved = await page.request.get(`${response.url()}/${encodeURIComponent(clientId)}`, {
      headers: { Authorization: `Bearer ${accountToken()}` },
    });
    expect(saved.ok()).toBe(true);
    return saved.json();
  }).toMatchObject({
    request_id: receipt.request_id,
    outcome: { operation: "compact", status: "failed", code: "compact_unconfirmed",
      compact: { effect: "unknown", request_returned: true } },
  });
  await expect(page.getByText("Compaction request returned. Effect unconfirmed.", { exact: true })).toBeVisible();
  await expect.poll(() => {
    const settled = frames.findIndex((frame) => frame.session_id === session.id && frame.type === "result"
      && frame.request_id === receipt.request_id && frame.terminal === true);
    if (settled < 0) return undefined;
    return frames.slice(settled + 1).find((frame) => frame.session_id === session.id && frame.type === "dispatch_state"
      && frame.dispatch_state?.active_request_id === null)?.dispatch_state;
  }).toMatchObject({
    paused: true,
    items: [{ request_id: followUp()?.request_id, summary: "A follow-up" }],
  });
  await expect(composer).toHaveValue("");
  await expect(queue).toContainText("Paused · 1 pending");
});

test("Antigravity text helpers report unavailable isolation and keep explicit inputs", async ({ page, request }) => {
  const agentName = "Antigravity parser owner";
  const agent = await request.post("http://localhost:8765/api/agents", {
    headers: { Authorization: `Bearer ${accountToken()}` },
    data: { name: agentName, backend: "antigravity-cli" },
  });
  expect(agent.status()).toBe(201);
  await page.goto("/");
  await enterAccountCredentials(page);
  const session = await createAntigravitySession(page, "Antigravity file viewer", agentName);
  const filename = "antigravity-viewer-report.md";
  const file = path.join(session.working_dir, filename);
  await writeFile(file, "# Manual report\n");
  const composer = page.locator(".chat-input-bar textarea");
  const viewer = page.getByRole("dialog");
  try {
    await composer.fill("/showme missing plan.md");
    await page.locator("button.btn-send").click();
    await expect(viewer.getByRole("alert")).toContainText("not found");
    await expect(viewer.getByRole("button", { name: "Search by description" })).toHaveCount(0);
    await viewer.getByRole("button", { name: "Close", exact: true }).click();

    await composer.fill("/showme the report");
    await page.locator("button.btn-send").click();
    await expect(viewer.getByRole("alert")).toContainText("no verified launch isolation");
    await expect(viewer.getByRole("textbox", { name: "File description" })).toHaveCount(0);
    await viewer.getByRole("button", { name: "Edit path" }).click();
    await viewer.getByRole("textbox", { name: "File path" }).fill("wrong.md");
    await viewer.getByRole("button", { name: "Open file", exact: true }).click();
    await expect(viewer.getByRole("alert")).toContainText("not found");
    await expect(viewer.getByRole("textbox", { name: "File description" })).toHaveCount(0);
    await expect(viewer.getByRole("button", { name: /Search conversation|Search by description/ })).toHaveCount(0);
    await viewer.getByRole("button", { name: "Edit path" }).click();
    await viewer.getByRole("textbox", { name: "File path" }).fill(filename);
    await viewer.getByRole("button", { name: "Open file", exact: true }).click();
    await expect(viewer.getByRole("heading", { name: "Manual report" })).toBeVisible();
  } finally {
    await rm(file, { force: true });
  }

  await viewer.getByRole("button", { name: "Close", exact: true }).click();
  await composer.fill("/schedule check the build every weekday");
  await page.locator("button.btn-send").click();
  await expect(page.getByText(/Natural-language scheduling is unavailable.*no verified launch isolation/)).toBeVisible();
  await composer.fill("/schedule 30m check the build");
  await page.locator("button.btn-send").click();
  await expect(page.getByText(/Scheduled "check the build"/)).toBeVisible();
});
