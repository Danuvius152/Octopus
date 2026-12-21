import type { IdleWarning } from "../api";
import type { components } from "../api/contracts";

export type InputAction = components["schemas"]["DispatchState"]["input_action"];
type InputReason = NonNullable<components["schemas"]["DispatchState"]["input_reason"]>;
export type AttemptActivity = components["schemas"]["AttemptActivity"];

export function readActivity(value: unknown): AttemptActivity | undefined {
  if (!value || typeof value !== "object") return undefined;
  const a = value as AttemptActivity;
  const count = (n: unknown) => typeof n === "number" && Number.isSafeInteger(n) && n >= 0;
  if (typeof a.attempt_id !== "string" || !a.attempt_id ||
      !count(a.idle_limit_seconds) || !count(a.overall_limit_seconds) ||
      !["backend", "global", "profile", "default"].includes(a.idle_policy_source) ||
      !(a.warning_seconds === null || (count(a.warning_seconds) && a.warning_seconds > 0 && a.warning_seconds < a.idle_limit_seconds)) ||
      !(a.coverage === "root" && count(a.unconfirmed_calls) || a.coverage === "root_and_child" && a.unconfirmed_calls === null) ||
      !(a.last_activity_at == null && a.last_activity_scope == null ||
        typeof a.last_activity_at === "string" && Number.isFinite(Date.parse(a.last_activity_at)) &&
        (a.last_activity_scope === "root" || a.last_activity_scope === "child" && a.coverage === "root_and_child"))) return undefined;
  return a;
}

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

export const reasonHints: Record<InputReason, string> = {
  capability_missing: "Queue because this connection does not support additional input.",
  route_mismatch: "Queue because the running tool routes could not be verified.",
  assembly_mismatch: "Queue because the tool configuration could not be verified at startup.",
  configuration_changed: inputHints.configuration_changed,
  tools_changed: "Queue because the available tools changed.",
  authority_revoked: "Queue because this turn no longer has permission to accept input.",
  earlier_delegation: "Queue behind an earlier delegation result.",
  earlier_background: "Queue behind an earlier background result.",
  earlier_message: "Queue behind an earlier message.",
  earlier_compact: "Queue behind pending compaction.",
};

export const isInputReason = (value: unknown): value is InputReason =>
  typeof value === "string" && Object.hasOwn(reasonHints, value);

/** The server's in-memory dispatch snapshot; revision is per session. */
export interface DispatchState {
  input_action?: InputAction;
  input_reason?: InputReason | null;
  generation: string;
  revision: number;
  paused: boolean;
  active_request_id: string | null;
  active_operation: "message" | "compact" | null;
  idle_warning?: IdleWarning | null;
  activity?: AttemptActivity | null;
  stop_target?: components["schemas"]["StopTarget"] | null;
  stop_status?: components["schemas"]["DispatchState"]["stop_status"];
  items: components["schemas"]["DispatchQueueItem"][];
}

export interface ActiveAttempt { request_id: string; attempt_id: string }

/** Undefined means incomplete/invalid; only explicit null confirms absence. */
export function readActiveAttempt(value: unknown, dispatch: DispatchState): ActiveAttempt | null | undefined {
  if (value === null) return dispatch.activity ? undefined : null;
  if (!value || typeof value !== "object" || !("request_id" in value) || !("attempt_id" in value) ||
      typeof value.request_id !== "string" || !value.request_id ||
      typeof value.attempt_id !== "string" || !value.attempt_id ||
      value.request_id !== dispatch.active_request_id ||
      (dispatch.activity && value.attempt_id !== dispatch.activity.attempt_id)) return undefined;
  return { request_id: value.request_id, attempt_id: value.attempt_id };
}

export function readDispatchState(value: unknown): DispatchState | null {
  if (!value || typeof value !== "object") return null;
  const data = value as DispatchState;
  const warning = data.idle_warning;
  const stop = data.stop_target;
  if (data.stop_status != null && (stop != null || !["stopping", "unconfirmed"].includes(data.stop_status))) return null;
  if (stop != null && (!Number.isSafeInteger(stop.revision) || stop.revision < 1 || stop.revision > data.revision ||
      typeof stop.request_id !== "string" || !stop.request_id ||
      !(stop.attempt_id === null || typeof stop.attempt_id === "string" && stop.attempt_id) ||
      !(stop.kind === "request" && stop.request_id === data.active_request_id &&
        (!data.activity || data.activity.attempt_id === stop.attempt_id) ||
        stop.kind === "claude_host" && data.active_request_id === null && stop.attempt_id))) return null;
  if (data.activity != null && (!readActivity(data.activity) || !data.active_request_id ||
      (warning != null && warning.attempt_id !== data.activity.attempt_id))) return null;
  if (typeof data.generation !== "string" || !data.generation ||
      (data.input_action !== undefined && !isInputAction(data.input_action)) ||
      (data.input_reason != null && !isInputReason(data.input_reason)) ||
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
