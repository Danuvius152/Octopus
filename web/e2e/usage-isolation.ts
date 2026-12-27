import { lstatSync, readFileSync, realpathSync } from "node:fs";
import path from "node:path";

const proxies = ["HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"];

// The live launcher can reap detached service children after Playwright exits.
// An enclosing targeted check has its own reservation and takes precedence.
export function liveRuntime(mode: string | undefined) {
  return mode === "real" ? process.env.OCTOPUS_E2E_LIVE_RUNTIME : undefined;
}

// The browser launcher owns the lifetime of the local audit proxy. Selection
// alone never authorizes starting a backend with the developer's HOME.
export function requireUsageIsolation(env: NodeJS.ProcessEnv, mounted: boolean) {
  const fail = () => { throw new Error("Usage isolation requires the audited provider launcher and read-only login"); };
  const provider = env.OCTOPUS_E2E_USAGE_PROVIDER;
  const launch = env.OCTOPUS_E2E_USAGE_LAUNCH;
  if (!env.OCTOPUS_TARGETED_CHECK_DIR && !env.OCTOPUS_E2E_LIVE_RUNTIME) return fail();
  if (!launch || !provider || !["codex", "claude-code", "antigravity-cli"].includes(provider)) return fail();
  const prepared = JSON.parse(readFileSync(launch, "utf8"));
  if (prepared.provider !== provider || !/^http:\/\/127\.0\.0\.1:\d+$/.test(prepared.proxy) ||
      proxies.some(k => env[k] !== prepared.proxy) || env.NO_PROXY !== "127.0.0.1,localhost,::1" ||
      env.no_proxy !== env.NO_PROXY) return fail();

  if (mounted && env.OCTOPUS_E2E_SCOPE !== "main") return fail();
  // Codex's inner file bind is installed between the runner and Playwright.
  if (provider === "codex" && !mounted) return;
  const file = provider === "codex" ? path.join(env.CODEX_HOME!, "auth.json")
    : provider === "claude-code" ? realpathSync(path.join(env.CLAUDE_CONFIG_DIR!, "settings.json"))
    : path.join(env.HOME!, ".gemini/antigravity-cli/antigravity-oauth-token");
  if (!lstatSync(file).isFile()) return fail();
  const target = realpathSync(file);
  const bound = readFileSync("/proc/self/mountinfo", "utf8").split("\n").some(line => {
    const fields = line.split(" ");
    const name = fields[4]?.replace(/\\([0-7]{3})/g, (_, octal) => String.fromCharCode(parseInt(octal, 8)));
    return name === target && fields[5].split(",").includes("ro");
  });
  if (!bound) fail();
}
