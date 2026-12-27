import { beforeAll, expect, it, vi } from "vitest";
import { collectExecutionPlan, executionPlan, playwrightArgs } from "../e2e/execution-plan";
import { spawn, spawnSync } from "node:child_process";
import { once } from "node:events";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";

interface Spec {
  file: string;
  tests: { projectName: string }[];
}
interface Suite {
  specs?: Spec[];
  suites?: Suite[];
}
function collectedSpecs(suites: Suite[]): Spec[] {
  return suites.flatMap((suite) => [
    ...(suite.specs ?? []),
    ...collectedSpecs(suite.suites ?? []),
  ]);
}

const files = ["app.spec.ts", "connectors.spec.ts"];
function checkUsageEntry(provider: string, login: "fixture" | "missing" | "dangling") {
  const root = mkdtempSync(path.join(os.tmpdir(), "usage-entry-"));
  try {
    const bin = path.join(root, "node_modules/.bin");
    mkdirSync(bin, { recursive: true });
    writeFileSync(path.join(bin, "playwright"), `#!/usr/bin/env node
if (process.argv.includes("--list")) {
  console.log(JSON.stringify({ errors: [], suites: [{ specs: [
    { file: "usage.spec.ts", tests: [{ projectName: "chromium" }] }
  ] }] }));
} else require("node:fs").writeFileSync("started", "unexpected");
`, { mode: 0o700 });
    const auth = path.join(root, "auth.json");
    if (login === "fixture") writeFileSync(auth, "fixture");
    if (login === "dangling") symlinkSync("missing", auth);
    const child = spawnSync("bun", [path.resolve("e2e/run.ts"), "real"], {
      cwd: root, encoding: "utf8",
      env: { PATH: process.env.PATH, HOME: root, CODEX_HOME: root, OCTOPUS_E2E_USAGE_PROVIDER: provider },
    });
    expect(child.status).toBe(1);
    expect(child.stderr).toContain(login === "fixture" ? "Usage isolation" : "auth.json");
    expect(existsSync(path.join(root, "started"))).toBe(false);
    expect(readdirSync(path.join(root, ".cache/octopus-tests"))).toEqual([]);
  } finally { rmSync(root, { recursive: true, force: true }); }
}

it.each(["codex", "claude-code", "antigravity-cli"])("rejects a bare %s Usage selection before dispatch", provider => {
  checkUsageEntry(provider, "fixture");
});

it.each(["missing", "dangling"] as const)("cleans up a %s Codex mount source", kind => {
  checkUsageEntry("codex", kind);
});

it("leaves live service state and CLI homes to the launcher after Playwright closes", () => {
  const root = mkdtempSync(path.join(os.tmpdir(), "live-owner-"));
  try {
    const bin = path.join(root, "node_modules/.bin");
    mkdirSync(bin, { recursive: true });
    const teardown = JSON.stringify(path.resolve("e2e/global-teardown.ts"));
    writeFileSync(path.join(bin, "playwright"), `#!/usr/bin/env bun
import { mkdirSync, writeFileSync } from "node:fs";
import path from "node:path";
if (process.argv.includes("--list")) {
  console.log(JSON.stringify({ errors: [], suites: [{ specs: [
    { file: "codex-app-server.spec.ts", tests: [{ projectName: "chromium" }] }
  ] }] }));
} else {
  const state = path.join(process.env.TMPDIR, "octopus-e2e-state");
  mkdirSync(state, { recursive: true });
  const database = path.join(state, "main.db");
  writeFileSync(database, "in use");
  writeFileSync("paths", JSON.stringify([database, process.env.CODEX_HOME, process.env.CLAUDE_CONFIG_DIR]));
  (await import(${teardown})).default();
}
`, { mode: 0o700 });
    const runtime = path.join(root, "launcher");
    const child = spawnSync("bun", [path.resolve("e2e/run.ts"), "real"], {
      cwd: root, encoding: "utf8", env: { PATH: process.env.PATH, HOME: root, OCTOPUS_E2E_LIVE_RUNTIME: runtime },
    });
    expect(child.status, child.stderr).toBe(0);
    const paths = JSON.parse(readFileSync(path.join(root, "paths"), "utf8")) as string[];
    for (const file of paths) {
      expect(file.startsWith(runtime + path.sep)).toBe(true);
      expect(existsSync(file)).toBe(true);
    }
  } finally { rmSync(root, { recursive: true, force: true }); }
});

it.each([false, true])("keeps a failed release partition and still records the independent partitions (cleanup error: %s)", (cleanupError) => {
  const root = mkdtempSync(path.join(os.tmpdir(), "octopus-e2e-evidence-"));
  try {
    const bin = path.join(root, "node_modules/.bin");
    mkdirSync(bin, { recursive: true });
    writeFileSync(path.join(bin, "playwright"), `#!/usr/bin/env node
const fs = require("node:fs");
const path = require("node:path");
const args = process.argv.slice(2);
if (args.includes("--list")) {
  fs.writeFileSync(process.env.PLAYWRIGHT_JSON_OUTPUT_FILE, JSON.stringify({ errors: [], suites: [{ specs: [
    { file: "local-fonts.spec.ts", tests: [{ projectName: "mock" }] },
    { file: "app.spec.ts", tests: [{ projectName: "chromium" }] },
    { file: "connectors.spec.ts", tests: [{ projectName: "installation" }] },
    { file: "accounts.spec.ts", tests: [{ projectName: "installation" }] }
  ] }] }));
} else {
  const failed = args.includes("--project=chromium");
  const startupFailure = failed && !${cleanupError};
  const scope = process.env.OCTOPUS_E2E_SCOPE;
  if (scope === "mock") {
    if (process.env.OCTOPUS_E2E_AUDIT_DIR) throw new Error("The mock project must not have a backend audit");
  } else {
    const audit = path.join(process.env.OCTOPUS_E2E_AUDIT_DIR, scope + ".jsonl");
    fs.writeFileSync(audit, '{"kind":"guard_installed"}\\n{"kind":"offline_ready"}\\n');
  }
  fs.writeFileSync(process.env.PLAYWRIGHT_JSON_OUTPUT_FILE, JSON.stringify({
    config: { workers: 2, metadata: startupFailure ? {} : { actualWorkers: 1 } },
    errors: startupFailure ? [{ message: "Service startup failed" }] : [], stats: {
      expected: startupFailure ? 0 : 1, unexpected: 0, flaky: 0, skipped: 0
    }
  }));
  if (failed && ${cleanupError}) process.exitCode = 7;
}
`, { mode: 0o700 });
    const destination = path.join(root, "evidence");
    const preload = path.join(root, "cleanup.ts");
    writeFileSync(preload, `
import { mock } from "bun:test";
import * as fs from "node:fs";
import path from "node:path";
const remove = fs.rmSync;
let retired = 0;
mock.module("node:fs", () => ({
  ...fs,
  rmSync(directory, options) {
    remove(directory, options);
    if (path.basename(directory).startsWith("e2e-runtime-") && ++retired === 2) {
      throw new Error("Injected cleanup failure");
    }
  },
}));
`);
    const trace = cleanupError ? ["--trace=on"] : [];
    const child = spawnSync("bun", [
      ...(cleanupError ? ["--preload", preload] : []), path.resolve("e2e/run.ts"), "offline", ...trace,
    ], {
      cwd: root, env: { ...process.env, OCTOPUS_E2E_EVIDENCE_DIR: destination }, encoding: "utf8",
    });
    expect(child.status, child.stderr || child.stdout).toBe(1);
    const result = JSON.parse(readFileSync(path.join(destination, "result.json"), "utf8"));
    expect(result.passed).toBe(false);
    expect(result.state).toBe("complete");
    expect(result.partitions.map(({ project, scope, status, returncode, workers }: Record<string, unknown>) =>
      [project, scope, status, returncode, workers])).toEqual([
      ["mock", "mock", "passed", 0, 1],
      ["chromium", "main", "failed", cleanupError ? 7 : 0, cleanupError ? 1 : null],
      ["installation", "main", "passed", 0, 1],
      ["installation", "accounts", "passed", 0, 1],
    ]);
    for (const phase of result.partitions) {
      const native = JSON.parse(readFileSync(phase.report, "utf8"));
      expect(phase.counts).toEqual({
        passed: native.stats.expected, failed: native.stats.unexpected, flaky: native.stats.flaky,
        skipped: native.stats.skipped, errors: native.errors.length,
      });
      const command: string[] = JSON.parse(readFileSync(path.join(path.dirname(phase.report), "argv.json"), "utf8"));
      expect(command.filter((arg) => arg.startsWith("--trace="))).toEqual(trace);
      expect(command).toContain("--forbid-only");
      expect(phase).not.toHaveProperty("argv");
    }
  } finally { rmSync(root, { recursive: true, force: true }); }
}, 10_000);

it("rejects focused Playwright tests during release collection", () => {
  const root = mkdtempSync(path.join(os.tmpdir(), "octopus-e2e-focused-"));
  try {
    symlinkSync(path.resolve("node_modules"), path.join(root, "node_modules"));
    writeFileSync(path.join(root, "playwright.config.cjs"), 'module.exports = { projects: [{ name: "chromium" }] };');
    writeFileSync(path.join(root, "app.spec.cjs"), `
const { test } = require("@playwright/test");
const { writeFileSync } = require("node:fs");
const path = require("node:path");
test.only("focused", () => {
  writeFileSync(path.join(process.env.OCTOPUS_E2E_AUDIT_DIR, "main.jsonl"),
    '{"kind":"guard_installed"}\\n{"kind":"offline_ready"}\\n');
});
test("case omitted by focus", () => { throw new Error("This case must not be silently omitted"); });
`);
    const destination = path.join(root, "evidence");
    const child = spawnSync("bun", [path.resolve("e2e/run.ts"), "offline"], {
      cwd: root, env: { ...process.env, OCTOPUS_E2E_EVIDENCE_DIR: destination }, encoding: "utf8",
    });
    expect(child.status, child.stderr || child.stdout).toBe(1);
    expect(child.stderr).toContain("item focused with '.only'");
    expect(child.stdout).not.toContain("services=backend+vite");
  } finally { rmSync(root, { recursive: true, force: true }); }
}, 10_000);

it("retains completed partition evidence when the runner is stopped during the next partition", async () => {
  const root = mkdtempSync(path.join(os.tmpdir(), "octopus-e2e-stop-"));
  const destination = path.join(root, "evidence");
  const active = path.join(root, "installation-started");
  symlinkSync(path.resolve("node_modules"), path.join(root, "node_modules"));
  writeFileSync(path.join(root, "playwright.config.cjs"), `module.exports = { projects: [
    { name: "chromium", testMatch: "**/app.spec.cjs" },
    { name: "installation", testMatch: "**/connectors.spec.cjs" },
  ] };`);
  const audit = `
const { test } = require("@playwright/test");
const { writeFileSync } = require("node:fs");
const path = require("node:path");
function recordAudit() {
  writeFileSync(path.join(process.env.OCTOPUS_E2E_AUDIT_DIR, "main.jsonl"),
    '{"kind":"guard_installed"}\\n{"kind":"offline_ready"}\\n');
}`;
  writeFileSync(path.join(root, "app.spec.cjs"), audit + 'test("first", () => recordAudit());');
  writeFileSync(path.join(root, "connectors.spec.cjs"), audit + `
test("second", async () => {
  recordAudit();
  writeFileSync(process.env.ACTIVE_PHASE, "");
  await new Promise(resolve => setTimeout(resolve, 5000));
});`);
  const child = spawn("bun", [path.resolve("e2e/run.ts"), "offline"], {
    cwd: root, env: { ...process.env, OCTOPUS_E2E_EVIDENCE_DIR: destination, ACTIVE_PHASE: active }, stdio: "ignore",
  });
  const closed = once(child, "close");
  try {
    await vi.waitFor(() => expect(existsSync(active)).toBe(true), { timeout: 8000 });
    child.kill("SIGTERM");
    expect(await closed).toEqual([143, null]);
    const result = JSON.parse(readFileSync(path.join(destination, "result.json"), "utf8"));
    expect(result).toMatchObject({ state: "interrupted", passed: false, partitions: [
      { project: "chromium", status: "passed", counts: { passed: 1 } },
      { project: "installation", status: "interrupted" },
    ] });
  } finally {
    child.kill();
    await closed;
    rmSync(root, { recursive: true, force: true });
  }
}, 15_000);

it("settles a partition that exits normally while the runner is stopping", () => {
  const root = mkdtempSync(path.join(os.tmpdir(), "octopus-e2e-stop-at-exit-"));
  const destination = path.join(root, "evidence");
  try {
    const bin = path.join(root, "node_modules/.bin");
    mkdirSync(bin, { recursive: true });
    writeFileSync(path.join(bin, "playwright"), `#!/usr/bin/env node
const { writeFileSync } = require("node:fs");
const path = require("node:path");
const report = process.env.PLAYWRIGHT_JSON_OUTPUT_FILE;
if (process.argv.includes("--list")) {
  writeFileSync(report, JSON.stringify({ errors: [], suites: [{ specs: [
    { file: "app.spec.ts", tests: [{ projectName: "chromium" }] },
    { file: "connectors.spec.ts", tests: [{ projectName: "installation" }] },
  ] }] }));
} else if (process.argv.includes("--project=chromium")) {
  const audit = path.join(process.env.OCTOPUS_E2E_AUDIT_DIR, "main.jsonl");
  writeFileSync(audit, '{"kind":"guard_installed"}\\n{"kind":"offline_ready"}\\n');
  writeFileSync(report, JSON.stringify({
    config: { metadata: { actualWorkers: 1 } }, errors: [],
    stats: { expected: 1, unexpected: 0, flaky: 0, skipped: 0 },
  }));
  process.on("SIGINT", () => process.exit(0));
  process.kill(process.ppid, "SIGTERM");
  setTimeout(() => process.exit(0), 250);
} else {
  throw new Error("A stop must prevent starting another partition");
}
`, { mode: 0o700 });
    const child = spawnSync("bun", [path.resolve("e2e/run.ts"), "offline"], {
      cwd: root, env: { ...process.env, OCTOPUS_E2E_EVIDENCE_DIR: destination }, encoding: "utf8", timeout: 6000,
    });
    expect(child.status, child.stderr || child.stdout).toBe(143);
    expect(child.stdout).toContain("Offline execution audit:");
    const result = JSON.parse(readFileSync(path.join(destination, "result.json"), "utf8"));
    expect(result).toMatchObject({ state: "interrupted", passed: false, partitions: [
      { project: "chromium", status: "passed", returncode: 0, counts: { passed: 1 } },
      { project: "installation", status: "not-run", counts: null },
    ] });
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

let root: string;
let environment: NodeJS.ProcessEnv;
let config: string;
beforeAll(() => {
  root = mkdtempSync(path.join(os.tmpdir(), "octopus-project-selection-"));
  config = `--config=${path.join(root, "playwright.config.cjs")}`;
  environment = { ...process.env, TMPDIR: root };
  symlinkSync(path.resolve("node_modules"), path.join(root, "node_modules"));
  writeFileSync(path.join(root, "playwright.config.cjs"), `module.exports = { projects: [
{ name: "chromium", testMatch: "**/app.spec.ts" },
{ name: "installation", testMatch: "**/connectors.spec.ts" },
] };`);
  for (const file of files) {
    writeFileSync(path.join(root, file), `import { test } from "@playwright/test"; test("example", () => {});`);
  }
  return () => rmSync(root, { recursive: true, force: true });
});
it.each([
  ["no project flag", [...files], files],
  ["inline flag before files", ["--project=installation", ...files], files],
  ["variadic flag after files", [...files, "--project", "chromium", "installation"], files],
  ["repeated flags", [...files, "--project=chromium", "--project=installation"], files],
  ["wildcard", [...files, "--project=*"], files],
  ["positional-only separator", ["--project=chromium", "--", "--project=installation"], ["--", "--project=installation"]],
] as const)("forwards shared flags after Playwright resolves %s", (_label, args, remaining) => {
  const selected = [{ project: "chromium", file: "app.spec.ts" }, { project: "installation", file: "connectors.spec.ts" }];
  expect(executionPlan([...args], selected)).toEqual([
    { project: "chromium", scope: "main", args: remaining },
    { project: "installation", scope: "main", args: playwrightArgs([...remaining], ["--workers=1"]) },
  ]);
});

it("uses native project, file and empty selection boundaries", () => {
  expect(collectExecutionPlan([config, "--project=INSTALL*", ...files], environment)).toEqual({
    configFile: config.slice("--config=".length),
    partitions: [{ project: "installation", scope: "main", args: [config, ...files, "--workers=1"] }],
  });
  expect(() => collectExecutionPlan([config, "--project=chromium", "--project=unknown"], environment)).toThrow(/Project/);
  expect(() => collectExecutionPlan([config, "no-such-file.spec.ts"], environment)).toThrow(/No tests found/);
}, 15_000);

it("reuses ordinary and exclusive services across repeats; only first-account stories restart", () => {
  const args = ["--repeat-each=6", "--workers=2", "--grep", "example"];
  const selected = [{ project: "chromium", file: "app.spec.ts" }, { project: "installation", file: "connectors.spec.ts" },
    { project: "installation", file: "accounts.spec.ts" }];
  const plan = executionPlan(args, selected);
  expect(plan).toHaveLength(8);
  expect(plan[0]).toEqual({ project: "chromium", scope: "main", args });
  expect(plan[1]).toEqual({ project: "installation", scope: "main", args: ["--repeat-each=6", "--grep", "example", "--workers=1"] });
  for (const partition of plan.slice(2)) {
    expect(partition).toEqual({ project: "installation", scope: "accounts", args: ["--grep", "example", "--workers=1", "--repeat-each=1"] });
  }
  expect(executionPlan(["--repeat-each", "2", "--workers", "2"], selected)).toHaveLength(4);
});

it("prepares account services only when the actual file/grep selection includes its story", () => {
  const root = mkdtempSync(path.join(os.tmpdir(), "octopus-scope-selection-"));
  try {
    const env = { ...process.env, OCTOPUS_E2E_MODE: "offline", OCTOPUS_E2E_AUDIT_DIR: root, TMPDIR: root };
    const reportFile = path.join(root, "execution.json");
    writeFileSync(reportFile, "execution report must survive internal collection");
    const { partitions: plan } = collectExecutionPlan(["local-fonts.spec.ts", "app.spec.ts", "accounts.spec.ts", "connectors.spec.ts"],
      { ...env, PLAYWRIGHT_JSON_OUTPUT_FILE: reportFile });
    expect(readFileSync(reportFile, "utf8")).toBe("execution report must survive internal collection");
    expect(plan.map(({ project, scope }) => [project, scope])).toEqual([
      ["mock", "mock"],
      ["chromium", "main"], ["installation", "main"], ["installation", "accounts"],
    ]);
    for (const partition of plan) {
      const child = spawnSync("node_modules/.bin/playwright", ["test", ...playwrightArgs(partition.args, [`--project=${partition.project}`, "--list", "--reporter=json"])], {
        encoding: "utf8", env: { ...env, OCTOPUS_E2E_SCOPE: partition.scope },
      });
      expect(child.status, child.stderr || child.stdout).toBe(0);
      const report = JSON.parse(child.stdout);
      expect(report.errors).toEqual([]);
      const collected = collectedSpecs(report.suites);
      expect(new Set(collected.flatMap(spec => spec.tests.map(test => test.projectName)))).toEqual(new Set([partition.project]));
      expect(collected.every(({ file }) => /accounts\.spec\.ts$/.test(file) === (partition.scope === "accounts"))).toBe(true);
    }
    expect(collectExecutionPlan(["app.spec.ts", "accounts.spec.ts", "--grep=rejects empty credentials"], env)
      .partitions.map(({ scope }) => scope)).toEqual(["main"]);
  } finally { rmSync(root, { recursive: true, force: true }); }
}, 20_000);
