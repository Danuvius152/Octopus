import type { IdleWarning } from "../api";
import type { components } from "../api/contracts";

/** The server's in-memory dispatch snapshot; revision is per session. */
export interface DispatchState {
  generation: string;
  revision: number;
  paused: boolean;
  active_request_id: string | null;
  active_operation: "message" | "compact" | null;
  idle_warning?: IdleWarning | null;
  items: components["schemas"]["DispatchQueueItem"][];
}

export interface ActiveAttempt { request_id: string; attempt_id: string }

/** Undefined means incomplete/invalid; only explicit null confirms absence. */
export function readActiveAttempt(value: unknown, dispatch: DispatchState): ActiveAttempt | null | undefined {
  if (value === null) return null;
  if (!value || typeof value !== "object" || !("request_id" in value) || !("attempt_id" in value) ||
      typeof value.request_id !== "string" || !value.request_id ||
      typeof value.attempt_id !== "string" || !value.attempt_id ||
      value.request_id !== dispatch.active_request_id) return undefined;
  return { request_id: value.request_id, attempt_id: value.attempt_id };
}

export function readDispatchState(value: unknown): DispatchState | null {
  if (!value || typeof value !== "object") return null;
  const data = value as DispatchState;
  const warning = data.idle_warning;
  if (typeof data.generation !== "string" || !data.generation ||
      !Number.isInteger(data.revision) || data.revision < 0 ||
      typeof data.paused !== "boolean" ||
      !(data.active_request_id === null || typeof data.active_request_id === "string") ||
      !(data.active_request_id === null ? data.active_operation === null : ["message", "compact"].includes(data.active_operation ?? "")) ||
      (warning != null && (!data.active_request_id || typeof warning.attempt_id !== "string" || !warning.attempt_id ||
        !Number.isInteger(warning.after_seconds) || warning.after_seconds <= 0 ||
        !Number.isInteger(warning.idle_seconds) || warning.idle_seconds < warning.after_seconds ||
        !Number.isInteger(warning.idle_limit_seconds) || warning.idle_limit_seconds <= warning.idle_seconds ||
        !["backend", "global", "profile", "default"].includes(warning.idle_policy_source) ||
        !(warning.in_flight === null || typeof warning.in_flight === "string"))) ||
      !Array.isArray(data.items) || !data.items.every((item) => item &&
        ["message", "compact"].includes(item.operation) &&
        typeof item.request_id === "string" && typeof item.source === "string" &&
        (item.reason_code == null || typeof item.reason_code === "string") &&
        typeof item.summary === "string" && typeof item.priority === "boolean")) return null;
  return data;
}
