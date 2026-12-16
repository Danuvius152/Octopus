import type { components } from "../api/contracts";

const exitMessages = {
  exit_pending: "Waiting for model probe exit. Retry after cleanup.",
  exit_failed: "Model probe exit could not be confirmed. Contact the administrator.",
} satisfies Record<NonNullable<components["schemas"]["ModelProbeUnavailable"]["code"]>, string>;

export function probeExitMessage(body: unknown): string | undefined {
  if (!body || typeof body !== "object" || !("code" in body)) return;
  const code = body.code;
  if (code === "exit_pending" || code === "exit_failed") return exitMessages[code];
}
