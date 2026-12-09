import { mkdirSync } from "node:fs";
import os from "node:os";
import path from "node:path";

import { defineConfig } from "@playwright/test";

const mode = process.env.OCTOPUS_E2E_MODE;
if (mode !== "offline" && mode !== "real") {
  throw new Error("Run E2E through bun run test:e2e:fast or test:e2e:llm (explicit execution mode required)");
}
const offline = mode === "offline";
const scope = process.env.OCTOPUS_E2E_SCOPE;
if (scope && scope !== "main" && scope !== "accounts" && scope !== "mock") throw new Error("Unknown E2E state scope");
const mock = scope === "mock";
if (mock && !offline) throw new Error("The mock project requires offline E2E");
const auditDir = process.env.OCTOPUS_E2E_AUDIT_DIR;
if (offline && !mock && !auditDir) throw new Error("Offline E2E requires a fresh runner audit directory");
const sharedVite = offline && scope === "main" && process.env.OCTOPUS_E2E_SHARED_VITE === "1";
const backendApp = offline ? "tests.e2e_backend:app" : "server.main:app";
const backendLoop = offline ? " --loop asyncio" : "";
const leasedService = "cd .. && .venv/bin/python -m scripts.targeted_check serve-playwright";

// Isolate the e2e backend's per-agent state (canonical memory/ + claude-home/)
// under a temp dir so runs never litter the developer's real
// ~/.octopus/agents (and never leave copied Claude credentials there). Removed
// in global-teardown. Exported so the teardown deletes the exact same path.
export const E2E_AGENTS_DIR = path.join(os.tmpdir(), "octopus-e2e-agents");

// Same isolation for agent-built applications (docs/implemented/applications.md §8):
// the e2e backend writes app directories under here instead of the
// developer's real ~/.octopus/applications. Removed in global-teardown.
export const E2E_APPLICATIONS_DIR = path.join(
  os.tmpdir(),
  "octopus-e2e-applications",
);

// And for the metrics database. The session DB is `:memory:` per run, but the
// metrics one defaulted to `octopus-metrics.db` in the repo root — so the suite
// wrote into the developer's own metrics file and, worse, inherited the last
// run's rows: "an empty section says so rather than rendering blank" can only be
// asserted against a database that is actually empty. Removed in
// global-teardown.
export const E2E_METRICS_DB = path.join(os.tmpdir(), "octopus-e2e-metrics.db");

// And for everything accounts brought with them (multi-tenancy.md §6): the
// master key the server *creates* on first use, the per-account directory
// tree, and a research job's scratch + report. All three default into
// `~/.octopus`, which on a developer's box is the state directory of the
// install they actually run. Removed in global-teardown.
export const E2E_STATE_DIR = path.join(os.tmpdir(), "octopus-e2e-state");

// First-account stories alone need an empty installation. The runner selects
// this service pair only for an actually collected accounts story, one fresh
// pair per story repetition. Other phases start only the main service pair.
export const E2E_ACCOUNTS_PORT = 8766;
export const E2E_ACCOUNTS_WEB_PORT = 5175;
export const E2E_ACCOUNTS_STATE_DIR = path.join(
  os.tmpdir(),
  "octopus-e2e-accounts",
);

// Made here, at config load, because uvicorn opens its metrics database before
// anything else runs and sqlite will not create the directory around it — the
// server exits "unable to open database file" and the run dies waiting for a
// port. The shared backend avoids this only by keeping its metrics DB loose in
// the temp directory.
if (scope === "accounts") mkdirSync(E2E_ACCOUNTS_STATE_DIR, { recursive: true });

// OAuth/setup and the database-wide agent-memory mutation guard are install
// state. The runner executes this partition exclusively, reusing its services
// across repeats. Wiki's offline fixture also pauses an installation worker.
const accountSpecs = ["**/accounts*.spec.ts"];
const installationSpecs = ["connectors", "accounts*", "agents", "pins", "agent-form-lifetime", "agent-collaboration", "resource-isolation", "wiki-job-cards"]
  .map((name) => `**/${name}.spec.ts`);
const mockSpecs = [
  "chat-follow-output", "chat-presentation-mock", "chat-window-positioning", "context-meter",
  "delegation-card-width", "foreground-escape", "history-pagination", "local-fonts",
  "message-details", "message-spacing", "native-items", "native-output", "paint-capture",
  "paused-dispatch-mock", "pdf-preview-mock", "question-interaction", "queued-compaction",
  "recoverable-input", "session-read-sharing", "vite-filesystem",
].map((name) => `**/${name}.spec.ts`);

export default defineConfig({
  testDir: "./e2e",
  // Select the bucket together with its execution mode. Real mode retains the
  // product entrypoint; neither mode can reuse the other's existing servers.
  ...(offline ? { grepInvert: /@llm/ } : { grep: /@llm/ }),
  ...(!mock && {
    globalSetup: "./e2e/global-setup.ts",
    globalTeardown: "./e2e/global-teardown.ts",
  }),
  timeout: 30_000,
  retries: 0,
  // Every spec drives ONE shared backend (a single uvicorn with an in-memory
  // DB) plus ONE Vite dev server, and each @llm turn spawns a real `claude`
  // process with its four MCP-server children. Playwright's default (half the
  // logical cores — 8 here) piles that many browsers, unbundled dev-server
  // page loads and concurrent model turns onto the box, and specs start
  // failing at `page.goto("/")` because the login page never finishes
  // loading. Capped so the suite is deterministic — and it costs nothing:
  // 8 workers took 4.2-4.4 min with 3 failures, 2 workers 2.6 min with none,
  // because the timeouts and worker restarts an overloaded run produces cost
  // far more than the parallelism saves.
  //
  // The same argument goes one step further for the `@llm` half, which
  // `test:e2e:llm` runs with `--workers=1`: two concurrent real-CLI turns on
  // this box time out about one run in three — a different test each time,
  // each passing alone — and serially the bucket is *faster* anyway (4.2 min
  // against 5.5). The pure-UI half keeps two workers, where they do help
  // (45 s).
  workers: 2,
  use: {
    baseURL: "http://localhost:5174",
    headless: true,
    serviceWorkers: offline ? "block" : "allow",
    ...(offline ? { trace: "off", screenshot: "only-on-failure" } : {}),
  },
  projects: [
    ...(offline && (!scope || mock) ? [{
      name: "mock",
      testMatch: mockSpecs,
      use: { browserName: "chromium" as const },
    }] : []),
    ...(!mock ? [{
      name: "chromium",
      testIgnore: [...installationSpecs, ...mockSpecs],
      use: { browserName: "chromium" as const },
    },
    {
      name: "installation",
      testMatch: scope === "accounts" ? accountSpecs : installationSpecs,
      ...(scope === "main" ? { testIgnore: accountSpecs } : {}),
      workers: 1,
      use: { browserName: "chromium" as const },
    }] : []),
  ].filter((project) => !process.env.OCTOPUS_E2E_UI_PROJECT || project.name === process.env.OCTOPUS_E2E_UI_PROJECT),
  webServer: mock ? [{
    command: `${leasedService} web -- bun dev --port 5174`,
    port: 5174,
    reuseExistingServer: false,
    timeout: 10_000,
  }] : [ ...(scope === "accounts" ? [] : [
    {
      command:
        `${leasedService} . -- .venv/bin/uvicorn ${backendApp}${backendLoop} --host 127.0.0.1 --port 8765`,
      port: 8765,
      reuseExistingServer: false,
      timeout: 10_000,
      env: {
        ...process.env,
        OCTOPUS_E2E_AUDIT_FILE: path.join(auditDir ?? "", "main.jsonl"),
        // The backend spawns the `claude` CLI directly via PATH lookup.
        // Preserve the caller's selected test CLI, with the typical install
        // location as a fallback for non-interactive shells.
        PATH: `${process.env.PATH ?? ""}:${process.env.HOME ?? ""}/.local/bin`,
        OCTOPUS_AUTH_TOKEN: "changeme",
        OCTOPUS_DEFAULT_BACKEND: "claude-code",
        // Tell pydantic-settings the actual uvicorn port (matches the
        // `port: 8765` above and `--port 8765` in the command). The bg
        // MCP server reads settings.port to build OCTOPUS_API_BASE; the
        // default 8000 would have its callback POSTs hit a dead socket
        // and leave the BgTaskChip stuck in "Waiting for bg task…".
        OCTOPUS_PORT: "8765",
        OCTOPUS_DB_PATH: ":memory:",
        // Not the repo's octopus-metrics.db: see E2E_METRICS_DB above.
        OCTOPUS_METRICS_DB_PATH: E2E_METRICS_DB,
        // Per-agent memory dirs (docs/implemented/memory.md) live under here; keep
        // them out of the developer's real ~/.octopus/agents. Cleaned in
        // e2e/global-teardown.ts.
        OCTOPUS_AGENTS_DIR: E2E_AGENTS_DIR,
        // Applications built by the e2e suite land here, not in the
        // developer's real ~/.octopus/applications.
        OCTOPUS_APPLICATIONS_DIR: E2E_APPLICATIONS_DIR,
        OCTOPUS_ATTACHMENTS_DIR: path.join(E2E_STATE_DIR, "attachments"),
        OCTOPUS_DEFAULT_WORKING_DIR: path.join(E2E_STATE_DIR, "workspace"),
        // Short auto-answer window so the AskUserQuestion-timeout e2e
        // fires in seconds instead of minutes. Existing interactive
        // real-CLI tests click within a second of the form appearing,
        // well under this budget.
        OCTOPUS_ASK_USER_QUESTION_TIMEOUT_SECONDS: "12",
        // Not the developer's own `~/.octopus`: see E2E_STATE_DIR above.
        OCTOPUS_MASTER_KEY_FILE: path.join(E2E_STATE_DIR, "master.key"),
        OCTOPUS_USERS_ROOT: path.join(E2E_STATE_DIR, "users"),
        OCTOPUS_WIKI_DIR: path.join(E2E_STATE_DIR, "wiki"),
        OCTOPUS_RESEARCH_DIR: path.join(E2E_STATE_DIR, "research"),
      },
    },
    ...(!sharedVite ? [{
      command: `${leasedService} web -- bun dev --port 5174`,
      port: 5174,
      reuseExistingServer: false,
      timeout: 10_000,
      env: {
        ...process.env,
        OCTOPUS_API_PORT: "8765",
      },
    }] : []),
  ]), ...(scope !== "accounts" ? [] : [
    {
      command:
        `${leasedService} . -- .venv/bin/uvicorn ${backendApp}${backendLoop} --host 127.0.0.1 --port ` +
        `${E2E_ACCOUNTS_PORT}`,
      port: E2E_ACCOUNTS_PORT,
      reuseExistingServer: false,
      timeout: 10_000,
      env: {
        ...process.env,
        OCTOPUS_E2E_AUDIT_FILE: path.join(auditDir ?? "", "accounts.jsonl"),
        PATH: `${process.env.PATH ?? ""}:${process.env.HOME ?? ""}/.local/bin`,
        OCTOPUS_AUTH_TOKEN: "changeme",
        OCTOPUS_DEFAULT_BACKEND: "claude-code",
        OCTOPUS_PORT: `${E2E_ACCOUNTS_PORT}`,
        OCTOPUS_DB_PATH: ":memory:",
        OCTOPUS_METRICS_DB_PATH: path.join(
          E2E_ACCOUNTS_STATE_DIR,
          "metrics.db",
        ),
        OCTOPUS_AGENTS_DIR: path.join(E2E_ACCOUNTS_STATE_DIR, "agents"),
        OCTOPUS_APPLICATIONS_DIR: path.join(
          E2E_ACCOUNTS_STATE_DIR,
          "applications",
        ),
        OCTOPUS_ATTACHMENTS_DIR: path.join(
          E2E_ACCOUNTS_STATE_DIR,
          "attachments",
        ),
        OCTOPUS_DEFAULT_WORKING_DIR: path.join(
          E2E_ACCOUNTS_STATE_DIR,
          "workspace",
        ),
        OCTOPUS_MASTER_KEY_FILE: path.join(
          E2E_ACCOUNTS_STATE_DIR,
          "master.key",
        ),
        OCTOPUS_USERS_ROOT: path.join(E2E_ACCOUNTS_STATE_DIR, "users"),
        OCTOPUS_WIKI_DIR: path.join(E2E_ACCOUNTS_STATE_DIR, "wiki"),
        OCTOPUS_RESEARCH_DIR: path.join(E2E_ACCOUNTS_STATE_DIR, "research"),
      },
    },
    {
      command: `${leasedService} web -- bun dev --port ${E2E_ACCOUNTS_WEB_PORT}`,
      port: E2E_ACCOUNTS_WEB_PORT,
      reuseExistingServer: false,
      timeout: 10_000,
      env: {
        ...process.env,
        OCTOPUS_API_PORT: `${E2E_ACCOUNTS_PORT}`,
        // Keep the accounts optimizer's cache across runs.
        VITE_CACHE_DIR: ".cache/vite-e2e-accounts",
      },
    },
  ]) ],
});
