import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";

import { expect, it } from "vitest";

it("retains raw Playwright module import errors when no offline partition starts", () => {
  const cache = path.join(os.homedir(), ".cache", "octopus-tests");
  mkdirSync(cache, { recursive: true });
  const root = mkdtempSync(path.join(cache, "collection-evidence-"));
  try {
    const config = path.join(root, "playwright.config.ts");
    const spec = path.join(root, "broken-import.spec.ts");
    const evidence = path.join(root, "evidence");
    writeFileSync(config, `console.log("before import failure");\nexport default { testDir: ".", projects: [{ name: "chromium" }] };\n`);
    writeFileSync(spec, `import "./absent-fixture";\n`);
    const result = spawnSync("bun", ["run", "test:e2e:fast", `--config=${config}`, "broken-import.spec.ts"], {
      encoding: "utf8",
      env: { ...process.env, OCTOPUS_E2E_EVIDENCE_DIR: evidence },
    });
    expect(result.error).toBeUndefined();
    expect(result.status, result.stderr).toBe(1);
    const run = JSON.parse(readFileSync(path.join(evidence, "run.json"), "utf8"));
    expect(run).toMatchObject({ mode: "offline" });
    expect(run).not.toHaveProperty("candidate");
    expect(run).not.toHaveProperty("argv");
    expect(existsSync(path.join(evidence, "inputs-after.json"))).toBe(false);
    const collection = path.join(evidence, "collection");
    expect(JSON.parse(readFileSync(path.join(collection, "argv.json"), "utf8"))).toContain(`--config=${config}`);
    const events = readFileSync(path.join(collection, "events.jsonl"), "utf8").trim().split("\n").map((line) => JSON.parse(line));
    expect(events).toContainEqual(expect.objectContaining({
      event: "error", phase: "collection", errors: [expect.objectContaining({
        message: expect.stringContaining("Cannot find module './absent-fixture'"),
        stack: expect.stringContaining(spec),
      })],
    }));
    const report = JSON.parse(readFileSync(path.join(collection, "playwright.json"), "utf8"));
    expect(report.errors).toContainEqual(expect.objectContaining({ message: expect.stringContaining("Cannot find module './absent-fixture'") }));
    expect(readFileSync(path.join(collection, "stdout.log"), "utf8")).toContain("before import failure");
    const summary = JSON.parse(readFileSync(path.join(evidence, "result.json"), "utf8"));
    expect(summary).toMatchObject({ passed: false, state: "collection-failed", partitions: [] });
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
}, 15_000);

it("flushes an unexpected pass before the next case completes", () => {
  const root = mkdtempSync(path.join(os.tmpdir(), "playwright-unexpected-pass-"));
  try {
    const events = path.join(root, "events.jsonl");
    const report = path.join(root, "report.json");
    const config = path.join(root, "playwright.config.cjs");
    symlinkSync(path.resolve("node_modules"), path.join(root, "node_modules"));
    writeFileSync(config, 'module.exports = { testDir: "." };');
    writeFileSync(path.join(root, "cases.spec.cjs"), `
const { test, expect } = require("@playwright/test");
const { readFileSync } = require("node:fs");
test("unexpected pass", () => { test.fail(); });
test("checks the outcome during execution", () => {
  const events = readFileSync(process.env.OCTOPUS_E2E_EVENTS_FILE, "utf8").trim().split("\\n").map(JSON.parse);
  expect(events).toContainEqual(expect.objectContaining({
    event: "test-end", title: "unexpected pass", status: "passed", expected_status: "failed", errors: [],
  }));
});
`);
    const result = spawnSync(path.resolve("node_modules/.bin/playwright"), [
      "test", "--workers=1", `--config=${config}`, "--reporter=json",
    ], {
      encoding: "utf8",
      env: {
        ...process.env,
        PW_TEST_REPORTER: path.resolve("e2e/playwright-evidence.ts"),
        OCTOPUS_E2E_EVIDENCE_PHASE: "execution",
        OCTOPUS_E2E_EVENTS_FILE: events,
        PLAYWRIGHT_JSON_OUTPUT_FILE: report,
      },
    });
    expect(result.error).toBeUndefined();
    expect(result.status, result.stdout + result.stderr).toBe(1);
    expect(JSON.parse(readFileSync(report, "utf8")).stats).toMatchObject({ expected: 1, unexpected: 1 });
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
}, 15_000);
