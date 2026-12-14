import type { IdleWarning } from "../api";
import type { components } from "../api/contracts";

export type InputAction = components["schemas"]["DispatchState"]["input_action"];

export const inputHints: Record<InputAction, string> = {
  send: "Send message",
  steer: "Send to the running turn",
  paused: "Send as a priority message. Earlier messages stay paused.",
  queued: "Queue behind earlier work.",
  compact: "Queue until compaction finishes.",
  wiki: "Queue as a separate Wiki request.",
  preparing: "Queue while the current turn starts.",
  retiring: "Queue until the current turn finishes.",
  no_target: "Queue because the active model is no longer accepting input.",
  unsupported: "Queue because this setup does not support additions to a running turn.",
  resume: "Queue because this resumed turn does not support additions.",
  restricted: "Queue because this conversation resumed with restricted tools.",
  configuration_changed: "Queue because the running configuration changed.",
  steer_pending_limit: "Queue because eight additions are already pending.",
  steer_retention_limit: "Queue because this run reached its limit of 256 inputs.",
};

export const isInputAction = (value: unknown): value is InputAction =>
  typeof value === "string" && Object.hasOwn(inputHints, value);

/** The server's in-memory dispatch snapshot; revision is per session. */
export interface DispatchState {
  input_action?: InputAction;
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
      (data.input_action !== undefined && !isInputAction(data.input_action)) ||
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
