import type { Application } from "../stores/sessionStore";

export type LatestBuild = NonNullable<Application["latest_build"]>;

const UNKNOWN_BUILD: LatestBuild = {
  state: "unknown",
  request_id: null,
  error: null,
};

export function latestBuild(app: Application): LatestBuild {
  return app.latest_build ?? UNKNOWN_BUILD;
}

export function isFailingBuildState(state: LatestBuild["state"]): boolean {
  return state === "failed" || state === "interrupted" || state === "unconfirmed";
}

export function hasBuildAlert(app: Application): boolean {
  return app.writer_exit_unconfirmed || app.status === "failed" || isFailingBuildState(latestBuild(app).state);
}

export function writerExitMessage(app: Application): string {
  return "A previous process may still be writing to this app. Stop it and restart Octopus to check again. " +
    "If automatic verification is unavailable, the process owner can verify all writers have stopped and run " +
    `octopus serve --confirm-app-writers-exited ${app.id}`;
}

export function isCommittedTerminal(state: LatestBuild["state"]): boolean {
  return state === "succeeded" || state === "failed" || state === "interrupted";
}

/** Stable identity for unread alert deduplication across repeated confirmations.
 * Returns null for healthy rows and standalone `unknown`. */
export function applicationAlertKey(app: Application): string | null {
  if (!hasBuildAlert(app)) return null;
  return JSON.stringify([app.session_id, latestBuild(app).request_id]);
}

export interface ApplicationDiagnostic {
  kind: "entrypoint" | "build";
  text: string;
}

/** Entrypoint / app error first, distinct request error second, deduplicated. */
export function applicationDiagnostics(app: Application): ApplicationDiagnostic[] {
  const items: ApplicationDiagnostic[] = [];
  const seen = new Set<string>();
  const add = (kind: ApplicationDiagnostic["kind"], raw: string | null | undefined) => {
    const text = (raw ?? "").trim();
    if (!text || seen.has(text)) return;
    seen.add(text);
    items.push({ kind, text });
  };

  if (app.status === "failed") {
    add("entrypoint", app.error || `${app.entrypoint} is unavailable.`);
  } else if (app.error) {
    add("entrypoint", app.error);
  }

  const build = latestBuild(app);
  if (isFailingBuildState(build.state)) {
    const fallback =
      build.state === "interrupted"
        ? "The latest build was interrupted."
        : build.state === "unconfirmed"
          ? "The latest build ended without a confirmed result."
          : "The latest build failed.";
    add("build", build.error || fallback);
  }
  return items;
}

export interface ApplicationStatusMeta {
  tone: "building" | "ready" | "warn";
  label: string;
  shortLabel: string;
}

export function applicationStatusMeta(
  app: Application,
  agentName?: string | null,
): ApplicationStatusMeta {
  if (app.writer_exit_unconfirmed) {
    return { tone: "warn", label: "Writer exit unconfirmed", shortLabel: "Blocked" };
  }
  const build = latestBuild(app);
  if (app.status === "building") {
    if (isCommittedTerminal(build.state)) {
      return { tone: "building", label: "Finishing…", shortLabel: "Finishing" };
    }
    return { tone: "building", label: "Building", shortLabel: "Building" };
  }
  if (app.status === "failed") {
    return { tone: "warn", label: "App unavailable", shortLabel: "Unavailable" };
  }
  if (build.state === "failed") {
    return { tone: "warn", label: "Build failed", shortLabel: "Failed" };
  }
  if (build.state === "interrupted") {
    return { tone: "warn", label: "Interrupted", shortLabel: "Interrupted" };
  }
  if (build.state === "unconfirmed") {
    return { tone: "warn", label: "Unconfirmed", shortLabel: "Unconfirmed" };
  }
  return {
    tone: "ready",
    label: `Built by ${agentName ?? "an agent"}`,
    shortLabel: "Ready",
  };
}
