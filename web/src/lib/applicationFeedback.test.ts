import { describe, expect, it } from "vitest";
import {
  applicationAlertKey,
  applicationDiagnostics,
  applicationStatusMeta,
  hasBuildAlert,
} from "./applicationFeedback";
import type { Application } from "../stores/sessionStore";

const makeApp = (patch: Partial<Application> = {}): Application => ({
  id: "a1",
  writer_exit_unconfirmed: false,
  name: "Todo",
  description: "Test app",
  icon: null,
  agent_id: "ag1",
  session_id: "s1",
  app_dir: "/apps/a1",
  entrypoint: "index.html",
  status: "ready",
  error: null,
  archived: false,
  pinned: true,
  pin_order: 1,
  created_at: "2026-12-28T00:00:00Z",
  updated_at: "2026-12-28T00:00:00Z",
  last_built_at: null,
  latest_build: { state: "unknown", request_id: null, error: null },
  ...patch,
});

describe("applicationFeedback", () => {
  it("prioritizes writer exit over an interrupted build", () => {
    const app = makeApp({ status: "building", writer_exit_unconfirmed: true });
    expect(applicationStatusMeta(app).shortLabel).toBe("Blocked");
    expect(hasBuildAlert(app)).toBe(true);
  });
  it("treats standalone unknown as silent and flags failed/interrupted/unconfirmed/entry failures", () => {
    expect(hasBuildAlert(makeApp())).toBe(false);
    expect(applicationAlertKey(makeApp())).toBeNull();

    for (const state of ["failed", "interrupted", "unconfirmed"] as const) {
      const app = makeApp({ status: "ready", latest_build: { state, request_id: "r1", error: "oops" } });
      expect(hasBuildAlert(app)).toBe(true);
      expect(applicationAlertKey(app)).toBe(applicationAlertKey(makeApp({ latest_build: { state: "failed", request_id: "r1", error: null } })));
    }

    const entryFail = makeApp({ status: "failed", error: "index.html is unavailable." });
    expect(hasBuildAlert(entryFail)).toBe(true);
    expect(applicationAlertKey(entryFail)).toBe(applicationAlertKey({ ...entryFail, error: "Missing" }));
  });

  it("distinguishes distinct failing requests and deduplicates identical errors", () => {
    const r1 = makeApp({ latest_build: { state: "failed", request_id: "r1", error: "boom" } });
    const r2 = makeApp({ latest_build: { state: "failed", request_id: "r2", error: "boom" } });
    expect(applicationAlertKey(r1)).not.toBe(applicationAlertKey(r2));

    const dup = makeApp({
      status: "failed",
      error: "index.html is unavailable.",
      latest_build: { state: "failed", request_id: "r1", error: "index.html is unavailable." },
    });
    expect(applicationDiagnostics(dup)).toEqual([
      { kind: "entrypoint", text: "index.html is unavailable." },
    ]);

    const distinct = makeApp({
      status: "failed",
      error: "index.html is unavailable.",
      latest_build: { state: "failed", request_id: "r1", error: "Syntax error" },
    });
    expect(applicationDiagnostics(distinct)).toEqual([
      { kind: "entrypoint", text: "index.html is unavailable." },
      { kind: "build", text: "Syntax error" },
    ]);
  });

  it("derives shared status metadata across building/finishing/ready/warn states", () => {
    expect(applicationStatusMeta(makeApp({ status: "building", latest_build: { state: "building", request_id: "r1", error: null } }))).toMatchObject({
      tone: "building",
      label: "Building",
    });
    expect(applicationStatusMeta(makeApp({ status: "building", latest_build: { state: "succeeded", request_id: "r1", error: null } }))).toMatchObject({
      tone: "building",
      label: "Finishing…",
      shortLabel: "Finishing",
    });
    expect(applicationStatusMeta(makeApp({ status: "ready", latest_build: { state: "interrupted", request_id: "r1", error: null } }))).toMatchObject({
      tone: "warn",
      label: "Interrupted",
    });
    expect(applicationStatusMeta(makeApp({ status: "ready", latest_build: { state: "unconfirmed", request_id: "r1", error: null } }))).toMatchObject({
      tone: "warn",
      label: "Unconfirmed",
    });
    expect(applicationStatusMeta(makeApp({ status: "ready", latest_build: { state: "succeeded", request_id: "r1", error: null } }), "Octo")).toMatchObject({
      tone: "ready",
      label: "Built by Octo",
      shortLabel: "Ready",
    });
  });
});
