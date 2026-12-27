import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, renameSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";

import { verifyOfflineAudit } from "./offline-audit";
import { liveRuntime, requireUsageIsolation } from "./usage-isolation";
import { collectExecutionPlan, playwrightArgs, uiModeArgs, type Partition } from "./execution-plan";

const [mode, ...args] = process.argv.slice(2);
if (mode !== "offline" && mode !== "real") throw new Error("Choose offline or real E2E mode");
const evidenceRoot = process.env.OCTOPUS_E2E_EVIDENCE_DIR && path.resolve(process.env.OCTOPUS_E2E_EVIDENCE_DIR);
const sourceRoot = fileURLToPath(new URL("../../", import.meta.url));
const python = path.join(sourceRoot, ".venv/bin/python");
const targetedRun = process.env.OCTOPUS_TARGETED_CHECK_DIR;
const launcherRoot = liveRuntime(mode);
const supervised = targetedRun || launcherRoot;
const cancellation = new AbortController();
let stoppedCode = 143;
const stopRequested = () => cancellation.signal.aborted || Boolean(targetedRun && existsSync(path.join(targetedRun, "stop")));
function stop(signal: NodeJS.Signals) {
  stoppedCode = signal === "SIGINT" ? 130 : 143;
  cancellation.abort();
}
// Playwright splits --reporter on commas. PW_TEST_REPORTER adds one literal path.
const evidenceReporter = fileURLToPath(new URL("./playwright-evidence.ts", import.meta.url));

function startEvidence(root: string): void {
  if (mode !== "offline" || uiModeArgs(args).interactive) throw new Error("Partition evidence requires headless offline execution");
  mkdirSync(root, { mode: 0o700 });
}

function writeRun(root: string, partitions: Partition[]): void {
  writeFileSync(path.join(root, "run.json"), JSON.stringify({
    mode, cwd: process.cwd(), collection: "collection",
    partitions: partitions.map(({ project, scope }) => [project, scope]),
  }, null, 2) + "\n", { mode: 0o600 });
}

function saveResult(root: string, state: "complete" | "running" | "interrupted" | "collection-failed",
  partitions: PartitionEvidence[], passed = false, collectionSeconds?: number): void {
  const destination = path.join(root, "result.json");
  const temporary = destination + ".tmp";
  writeFileSync(temporary, JSON.stringify({
    state, passed, collection_seconds: collectionSeconds, partitions,
  }, null, 2) + "\n", { mode: 0o600 });
  renameSync(temporary, destination);
}

let testRoot = launcherRoot || path.join(os.homedir(), ".cache", "octopus-tests");
if (targetedRun) {
  const reservation = spawnSync(python, ["-m", "scripts.targeted_check", "reserve-playwright", targetedRun],
    { cwd: sourceRoot, encoding: "utf8", stdio: ["ignore", "pipe", "inherit"] });
  if (reservation.error) throw reservation.error;
  if (reservation.status !== 0) process.exit(reservation.status ?? 1);
  testRoot = reservation.stdout.trim();
  if (evidenceRoot) {
    const actual = path.join(realpathSync(path.dirname(evidenceRoot)), path.basename(evidenceRoot));
    const relative = path.relative(realpathSync(testRoot), actual);
    if (!relative || (relative !== ".." && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative)))
      throw new Error("Playwright evidence must be outside the targeted runtime");
  }
}
if (evidenceRoot) startEvidence(evidenceRoot);
if (stopRequested()) {
  if (evidenceRoot) {
    writeRun(evidenceRoot, []);
    saveResult(evidenceRoot, "interrupted", []);
  }
  process.exit(stoppedCode);
}
mkdirSync(testRoot, { recursive: true, mode: 0o700 });
const collectionStarted = performance.now();
const selectionRoot = mkdtempSync(path.join(testRoot, "e2e-selection-"));
const { partitions: plan, configFile } = (() => {
  const selectedArgs = evidenceRoot ? playwrightArgs(args, ["--forbid-only"]) : args;
  try {
    const collectionDir = evidenceRoot && path.join(evidenceRoot, "collection");
    if (collectionDir) mkdirSync(collectionDir, { mode: 0o700 });
    return collectExecutionPlan(selectedArgs, { ...process.env, OCTOPUS_E2E_MODE: mode, OCTOPUS_E2E_SHARED_VITE: undefined,
      OCTOPUS_E2E_AUDIT_DIR: selectionRoot, TMPDIR: selectionRoot },
    collectionDir ? { directory: collectionDir, reporter: evidenceReporter } : undefined);
  } catch (error) {
    if (evidenceRoot) {
      writeRun(evidenceRoot, []);
      saveResult(evidenceRoot, "collection-failed", [], false, (performance.now() - collectionStarted) / 1000);
    }
    throw error;
  } finally {
    if (!supervised) rmSync(selectionRoot, { recursive: true, force: true });
  }
})();
const collectionSeconds = (performance.now() - collectionStarted) / 1000;
if (evidenceRoot) writeRun(evidenceRoot, plan);

function startMainVite() {
  const runtime = mkdtempSync(path.join(testRoot, "e2e-vite-"));
  const readyFile = path.join(runtime, "ready");
  const script = fileURLToPath(new URL("./vite-service.ts", import.meta.url));
  const child = spawn(python, ["-m", "scripts.targeted_check", "serve-playwright", "web", "--", "node", script, readyFile], {
    cwd: sourceRoot, stdio: ["ignore", "inherit", "inherit"],
    env: { ...process.env, TMPDIR: runtime, OCTOPUS_E2E_MODE: mode, OCTOPUS_E2E_SCOPE: "main", OCTOPUS_API_PORT: "8765" },
  });
  let failure: Error | undefined;
  let exited = false;
  child.on("error", (error) => { failure = error; });
  const closed = new Promise<void>((resolve) => child.once("close", () => {
    exited = true;
    resolve();
  }));
  return {
    async ready() {
      const deadline = performance.now() + 10_000;
      while (!stopRequested() && !failure && !exited && child.exitCode === null && child.signalCode === null) {
        if (existsSync(readyFile) && readFileSync(readyFile, "utf8") === String(child.pid)) return;
        if (performance.now() >= deadline) throw new Error("Shared E2E Vite did not become ready");
        await delay(50);
      }
      if (!stopRequested()) throw failure ?? new Error("Shared E2E Vite exited before its consumers finished");
    },
    async close() {
      const unexpectedExit = exited || child.exitCode !== null || child.signalCode !== null;
      child.kill("SIGTERM");
      const alarm = setTimeout(() => child.kill("SIGKILL"), 5000);
      try {
        await closed;
        // Vite's signal handler closes the server and exits with 128 + SIGTERM.
        if (!stopRequested() && (unexpectedExit || ![0, 143].includes(child.exitCode ?? -1)))
          throw failure ?? new Error("Shared E2E Vite did not retire normally");
      } finally {
        clearTimeout(alarm);
        if (!targetedRun) rmSync(runtime, { recursive: true, force: true });
      }
    },
    pid: child.pid,
  };
}

function partitionCommand(project: string, args: string[], directory?: string): string[] {
  const options = [`--project=${project}`];
  if (directory) {
    options.push("--reporter=line,json", `--output=${path.join(directory, "artifacts")}`);
  }
  return ["./node_modules/.bin/playwright", "test", ...playwrightArgs(args, options)];
}

function prepareRuntime(runtimeDir: string, mock: boolean) {
  const environment = { ...process.env };
  const provider = mode === "real" ? environment.OCTOPUS_E2E_USAGE_PROVIDER : undefined;
  const mounts: string[] = [];
  environment.TMPDIR = path.join(runtimeDir, supervised ? "t" : "tmp");
  mkdirSync(environment.TMPDIR);
  if (!mock) {
    // Codex refuses helper installation when CODEX_HOME is inside TMPDIR.
    // Both remain owned by this run, with provider homes beside its temp tree.
    for (const [variable, directory, files] of [
      ["CODEX_HOME", ".codex", ["auth.json", "config.toml"]],
      ["CLAUDE_CONFIG_DIR", ".claude", [".credentials.json", "settings.json", ".claude.json"]],
    ] as const) {
      const source = environment[variable] || path.join(os.homedir(), directory);
      const destination = path.join(runtimeDir, directory);
      mkdirSync(destination);
      // Reuse live login references without writing CLI output into the host installation.
      const selected = !provider || provider === (variable === "CODEX_HOME" ? "codex" : "claude-code");
      if (mode === "real" && selected) {
        for (const file of files) {
          if (provider === "codex" && file === "auth.json") {
            // Quota ownership rejects linked auth files. Mount the selected
            // file read-only inside this run without copying its contents.
            mounts.push("--ro-bind", realpathSync(path.join(source, file)), path.join(destination, file));
            continue;
          }
          if (existsSync(path.join(source, file))) symlinkSync(path.join(source, file), path.join(destination, file));
        }
      }
      environment[variable] = destination;
    }
    environment.OCTOPUS_CODEX_HOME_DIR = path.join(runtimeDir, "credentials");
    environment.OCTOPUS_LARGE_PROMPTS_DIR = path.join(runtimeDir, "large-prompts");
    // Opening Usage may query host quotas. Only the explicit AGY story
    // may reach that CLI, even if the developer is signed in.
    if (mode === "real" && provider !== "antigravity-cli")
      environment.OCTOPUS_ANTIGRAVITY_CLI_BINARY = path.join(runtimeDir, "unavailable-agy");
  }
  if (provider) requireUsageIsolation(environment, false);
  return { environment, mounts };
}

type PartitionExit = number | "not-run" | "interrupted";

async function run(project: string, scope: Partition["scope"], command: string[], sharedVite: boolean,
  evidence?: PartitionEvidence): Promise<PartitionExit> {
  const { interactive } = uiModeArgs(command.slice(2));
  const mock = scope === "mock";
  if (mock && mode !== "offline") throw new Error("The mock project requires offline E2E");
  // Stay outside managed installation roots and CLI-restricted system temp dirs.
  // Each run owns fresh mutable state, even after an interrupted prior run.
  // Keep audit evidence outside runtime cleanup so late violations still count.
  const evidenceDir = evidence && path.dirname(evidence.report);
  const auditDir = mock || mode === "real" ? undefined : evidenceDir ?? mkdtempSync(path.join(targetedRun || testRoot, "e2e-audit-"));
  if (evidenceDir) {
    mkdirSync(evidenceDir, { mode: 0o700 });
    writeFileSync(path.join(evidenceDir, "argv.json"), JSON.stringify(command) + "\n", { mode: 0o600 });
  }
  const runtimeDir = mkdtempSync(path.join(testRoot, supervised ? "r-" : "e2e-runtime-"));
  let status: number;
  try {
    if (stopRequested()) return "not-run";
    const { environment, mounts } = prepareRuntime(runtimeDir, mock);
    const services = mock ? "vite" : `backend+${sharedVite ? "shared-vite" : "vite"}; audit=${auditDir}`;
    console.log(`E2E mode=${mode}; project=${project}; scope=${scope}; services=${services}`);
    if (evidence) {
      environment.PLAYWRIGHT_JSON_OUTPUT_FILE = evidence.report;
      environment.PW_TEST_REPORTER = evidenceReporter;
      environment.OCTOPUS_E2E_EVENTS_FILE = evidence.events;
      environment.OCTOPUS_E2E_EVIDENCE_PHASE = "execution";
    }
    const started = path.join(runtimeDir, "playwright-started");
    // The root bind is nodev. Workers and CLI subprocesses open /dev/null.
    const launch = mounts.length
      ? ["bwrap", "--die-with-parent", "--bind", "/", "/", "--dev", "/dev", ...mounts, "--", ...command] : command;
    const argv = targetedRun
      ? [python, "-m", "scripts.targeted_check", "dispatch-playwright", targetedRun, process.cwd(), started, "--", ...launch]
      : launch;
    const child = spawn(argv[0], argv.slice(1), {
      cwd: targetedRun ? sourceRoot : undefined,
      stdio: "inherit",
      signal: cancellation.signal,
      killSignal: targetedRun ? "SIGTERM" : "SIGINT",
      env: { ...environment, OCTOPUS_E2E_MODE: mode, OCTOPUS_E2E_AUDIT_DIR: auditDir, OCTOPUS_E2E_SCOPE: scope,
        OCTOPUS_E2E_SHARED_VITE: sharedVite ? "1" : undefined,
        // Native UI can change its project filter after opening. Only this
        // prepared phase exists in its config, so it cannot cross state scopes.
        OCTOPUS_E2E_UI_PROJECT: interactive ? project : undefined },
    });
    child.on("error", (error: NodeJS.ErrnoException) => {
      if (error.code !== "ABORT_ERR") console.error(error);
    });
    const [code, signal] = await new Promise<[number | null, NodeJS.Signals | null]>((resolve) => {
      child.once("close", (code, signal) => resolve([code, signal]));
    });
    if (targetedRun && stopRequested() && !existsSync(started)) return "not-run";
    if (evidence) Object.assign(evidence, { returncode: code, signal });
    if (stopRequested() && (code === null || code >= 128)) return "interrupted";
    status = code ?? 1;
  } finally {
    if (!supervised) rmSync(runtimeDir, { recursive: true, force: true });
  }
  // The child closes after Playwright's webServer teardown: late, swallowed
  // startup/cleanup violations count too. Missing/unreadable audits fail closed.
  if (mode === "offline" && auditDir) {
    const auditFile = path.join(auditDir, `${scope}.jsonl`);
    if (interactive && readdirSync(auditDir).length === 0) {
      console.log("UI closed without backend setup; no offline test execution was audited.");
      return status;
    }
    try {
      console.log("Offline execution audit:", verifyOfflineAudit(
        [auditFile], { allowRestarts: interactive },
      ));
    } catch (error) {
      console.error(error);
      status = 1;
    }
  }
  return status;
}

interface PartitionEvidence {
  project: string;
  scope: Partition["scope"];
  report: string;
  events: string;
  status: "not-run" | "passed" | "failed" | "interrupted";
  returncode?: number | null;
  signal?: string | null;
  duration_seconds?: number;
  workers?: number | null;
  counts: Record<string, number> | null;
}

async function runPartitions(root?: string): Promise<number> {
  const partitions = root ? plan.map<PartitionEvidence>(({ project, scope }, index) => {
    const directory = path.join(root, `${index + 1}-${project}-${scope}`);
    return { project, scope, report: path.join(directory, "playwright.json"),
      events: path.join(directory, "events.jsonl"), status: "not-run", counts: null };
  }) : [];
  const interrupt = () => {
    if (root) saveResult(root, "interrupted", partitions, false, collectionSeconds);
    return stoppedCode;
  };
  // Native debug/UI and custom configs own their webServer lifecycles.
  const separator = args.indexOf("--");
  const flags = separator === -1 ? args : args.slice(0, separator);
  const main = plan.filter(({ scope }) => scope === "main");
  const share = mode === "offline" && main.length === 2 && !process.env.PWDEBUG
    && !uiModeArgs(args).interactive
    && !flags.some((arg) => /^--(debug|headed|list)(=|$)/.test(arg))
    && configFile === path.join(sourceRoot, "web/playwright.config.ts")
    && realpathSync(process.cwd()) === path.join(realpathSync(sourceRoot), "web");
  let vite: ReturnType<typeof startMainVite> | undefined;
  try {
    if (!plan.length) console.error("No tests found");
    for (const [index, partition] of plan.entries()) {
      if (stopRequested()) return interrupt();
      const row = partitions[index];
      const started = performance.now();
      const sharedVite = share && partition.scope === "main";
      let status: PartitionExit = 1;
      try {
        if (sharedVite) {
          if (partition === main[0]) {
            vite = startMainVite();
            await vite.ready();
            if (!stopRequested()) console.log(`E2E shared Vite ready (pid ${vite.pid})`);
          } else {
            if (!vite) throw new Error("Shared E2E Vite did not start");
            await vite.ready();
          }
          if (stopRequested()) return interrupt();
        }
        const command = partitionCommand(partition.project, partition.args, row && path.dirname(row.report));
        status = await run(partition.project, partition.scope, command, sharedVite, row);
      } catch (error) {
        console.error(error);
      } finally {
        if (vite && (partition === main[1] || stopRequested())) {
          try {
            await vite.close();
          } catch (error) {
            console.error(error);
            if (typeof status === "number") status = 1;
          }
          vite = undefined;
        }
      }
      if (typeof status !== "number") {
        if (row) row.status = status;
        return interrupt();
      }
      if (row) {
        settlePartition(row, status, started);
      }
      if (stopRequested()) return interrupt();
      if (root && index + 1 < plan.length) {
        saveResult(root, "running", partitions, false, collectionSeconds);
      } else if (!row && status !== 0) {
        return status;
      }
    }
  } finally {
    if (vite) await vite.close();
  }
  if (stopRequested()) return interrupt();
  const passed = plan.length > 0 && partitions.every(({ status }) => status === "passed");
  if (root) {
    saveResult(root, "complete", partitions, passed, collectionSeconds);
    console.log(`Offline E2E ${passed ? "passed" : "failed"}: ${partitions.filter(({ status }) => status === "passed").length}/${partitions.length} partitions passed. Evidence: ${path.join(root, "result.json")}`);
  }
  return passed ? 0 : 1;
}

function settlePartition(row: PartitionEvidence, status: number, started: number) {
  row.duration_seconds = (performance.now() - started) / 1000;
  try {
    const report = JSON.parse(readFileSync(row.report, "utf8"));
    const { expected, unexpected, flaky, skipped } = report.stats;
    if (![expected, unexpected, flaky, skipped].every((count) => Number.isInteger(count) && count >= 0))
      throw new Error("Invalid native Playwright test counts");
    row.workers = report.config.metadata?.actualWorkers ?? null;
    row.counts = { passed: expected, failed: unexpected, flaky, skipped, errors: report.errors.length };
    if (!expected || unexpected || flaky || report.errors.length) status = 1;
  } catch (error) {
    if (stopRequested()) {
      row.status = "interrupted";
      return;
    }
    status = 1;
    console.error(error);
  }
  row.status = status === 0 ? "passed" : "failed";
}

process.once("SIGINT", stop);
process.once("SIGTERM", stop);
try {
  process.exitCode = await runPartitions(evidenceRoot || undefined);
} finally {
  process.off("SIGINT", stop);
  process.off("SIGTERM", stop);
}
