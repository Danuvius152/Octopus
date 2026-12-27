import { rmSync } from "node:fs";

import {
  E2E_AGENTS_DIR,
  E2E_APPLICATIONS_DIR,
  E2E_ACCOUNTS_STATE_DIR,
  E2E_STATE_DIR,
} from "../playwright.config";
import { liveRuntime } from "./usage-isolation";

// Remove the isolated per-agent state tree the e2e backend wrote (memory/ +
// claude-home/ per test agent), so e2e runs never accumulate state — or stray
// copied Claude credentials — on disk.
export default function globalTeardown(): void {
  // This hook runs before webServer shutdown. A supervising process owns
  // the entire partition until it has reaped the service descendants.
  if (process.env.OCTOPUS_TARGETED_CHECK_DIR || liveRuntime(process.env.OCTOPUS_E2E_MODE)) return;
  rmSync(E2E_AGENTS_DIR, { recursive: true, force: true });
  // Same for the application directories agents built during the run
  // (docs/implemented/applications.md §8).
  rmSync(E2E_APPLICATIONS_DIR, { recursive: true, force: true });
  // Remove both databases, the isolated master key and account directories.
  rmSync(E2E_STATE_DIR, { recursive: true, force: true });
  // Everything the accounts backend wrote: its own agents, applications,
  // workspace, master key and per-account directories.
  rmSync(E2E_ACCOUNTS_STATE_DIR, { recursive: true, force: true });
}
