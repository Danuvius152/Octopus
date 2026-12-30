import { afterEach, describe, expect, it, vi } from "vitest";

afterEach(() => {
  vi.unstubAllEnvs();
  vi.resetModules();
});

describe("Playwright execution-mode boundary", () => {
  it.each(["codex", "claude-code", "antigravity-cli"])("refuses unprepared %s Usage via native Playwright", async provider => {
    vi.stubEnv("OCTOPUS_E2E_MODE", "real");
    vi.stubEnv("OCTOPUS_E2E_USAGE_PROVIDER", provider);
    vi.stubEnv("OCTOPUS_E2E_SCOPE", undefined);
    await expect(import("../playwright.config")).rejects.toThrow("Usage isolation");
  });
  for (const mode of ["offline", "real"]) {
    for (const scope of [undefined, "main", "accounts"]) it(`${mode}/${scope ?? "collection"} prepares only its service pair`, async () => {
      vi.stubEnv("OCTOPUS_E2E_MODE", mode);
      vi.stubEnv("OCTOPUS_E2E_AUDIT_DIR", "/tmp/config-audit-only");
      vi.stubEnv("OCTOPUS_E2E_SCOPE", scope);
      const { default: config } = await import("../playwright.config");
      const servers = config.webServer as { command: string; port: number; reuseExistingServer: boolean }[];
      expect(servers).toHaveLength(2);
      expect(servers.map((server) => server.port)).toEqual(scope === "accounts" ? [8766, 5175] : [8765, 5174]);
      expect(servers.every((server) => server.reuseExistingServer === false)).toBe(true);
      expect(servers[0].command).toContain(mode === "offline" ? "tests.e2e_backend:app" : "server.main:app");
      expect(servers[0].command).toContain("--no-proxy-headers");
      expect(String(mode === "offline" ? config.grepInvert : config.grep)).toBe("/@llm/");
      const projects = config.projects!;
      const collectingOffline = mode === "offline" && !scope;
      expect(projects.map((project) => project.name)).toEqual(collectingOffline ? ["mock", "chromium", "installation"] : ["chromium", "installation"]);
      const integration = projects.find((project) => project.name === "chromium")!;
      const installation = projects.find((project) => project.name === "installation")!;
      expect(installation.workers).toBe(1);
      if (scope === "accounts") expect(installation.testMatch).toEqual(["**/accounts*.spec.ts"]);
      else {
        expect(integration.testIgnore).toEqual(expect.arrayContaining(installation.testMatch as string[]));
        expect(installation.testMatch).toEqual(expect.arrayContaining(["**/connectors.spec.ts", "**/agents.spec.ts", "**/wiki-job-cards.spec.ts"]));
        expect(installation.testIgnore).toEqual(scope === "main" ? ["**/accounts*.spec.ts"] : undefined);
      }
    });
  }
  it("loads the offline mock project with only Vite and no account hooks or backend audit", async () => {
    vi.stubEnv("OCTOPUS_E2E_MODE", "offline");
    vi.stubEnv("OCTOPUS_E2E_SCOPE", "mock");
    vi.stubEnv("OCTOPUS_E2E_AUDIT_DIR", undefined);
    const { default: config } = await import("../playwright.config");
    expect(config.projects?.map(({ name }) => name)).toEqual(["mock"]);
    expect(config.webServer).toEqual([
      expect.objectContaining({ command: expect.stringContaining("serve-playwright web -- bun dev"), port: 5174, reuseExistingServer: false }),
    ]);
    expect(config.globalSetup).toBeUndefined();
    expect(config.globalTeardown).toBeUndefined();
    expect(config.use?.serviceWorkers).toBe("block");
  });
  it("rejects implicit mode instead of starting a default model backend", async () => {
    vi.stubEnv("OCTOPUS_E2E_MODE", undefined);
    await expect(import("../playwright.config")).rejects.toThrow("explicit execution mode");
  });
});
