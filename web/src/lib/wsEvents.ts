import type { components } from "../api/contracts";
import type { Agent, Application, AttachmentMetadata, Delegation, QuestionItem, SessionInfo } from "../stores/sessionStore";
import { isInputAction, isInputReason, readActivity, readDispatchState, type DispatchState } from "./sessionDispatch";
import { readRuntimeMetadata } from "./toolIdentity";
import { readContextState, type ContextState } from "./sessionContext";
import { isDelegationPhase, isDelegationState } from "./delegationState";
import { readArchiveResult } from "./sessionArchive";
import { isVersionedAnswer, orderedAnswerSequences, usesAnswerPromotions, versionedTerminalBinds } from "./versionedAnswer";
import { isToolPatchShape, toolPatchFields } from "./toolPatch";
import { validVersionedTool } from "./versionedTool";
import { thinkingItemKey } from "./nativeOutput";
import { isAcpForm } from "./acpForms";
import { isAcpCompactionPatch } from "./acpCompaction";
import { isResumeEvidence, resumeRisks } from "./turnOutcome";
import { isConversationHandoffSource } from "./conversationHandoff";
import { isRootRange, rootSourceMatches, validRootContent, validRootPlaceholder } from "./rootText";

type Guard<T> = (value: unknown) => value is T;
type Value<G> = G extends Guard<infer T> ? T : never;
type Rules = Record<string, Guard<unknown>>;
type Fields<S extends Rules> = { [K in keyof S as undefined extends Value<S[K]> ? never : K]: Value<S[K]> } &
  { [K in keyof S as undefined extends Value<S[K]> ? K : never]?: Value<S[K]> };
type Dto = components["schemas"];
/** Provider tool arguments and display metadata have no Octopus-owned schema. */
type OpaquePayload = Record<string, unknown>;

const record: Guard<OpaquePayload> = (v): v is OpaquePayload => v !== null && typeof v === "object" && !Array.isArray(v);
const text: Guard<string> = (v): v is string => typeof v === "string";
const id: Guard<string> = (v): v is string => text(v) && v.length > 0;
const number: Guard<number> = (v): v is number => typeof v === "number" && Number.isFinite(v);
const integer: Guard<number> = (v): v is number => number(v) && Number.isSafeInteger(v) && v >= 0;
const positive: Guard<number> = (v): v is number => integer(v) && v > 0;
const boolean: Guard<boolean> = (v): v is boolean => typeof v === "boolean";
const optional = <T,>(check: Guard<T>): Guard<T | undefined> => (v): v is T | undefined => v === undefined || check(v);
const nullable = <T,>(check: Guard<T>): Guard<T | null> => (v): v is T | null => v === null || check(v);
const maybeText = optional(nullable(text));
const maybeNumber = optional(nullable(number));
const array = <T,>(check: Guard<T>): Guard<T[]> => (v): v is T[] => Array.isArray(v) && v.every(check);
const oneOf = <const T extends string | number,>(...values: T[]): Guard<T> => (v): v is T => values.some((choice) => choice === v);

// These field readers belong only to this wire boundary. Keep extra fields for
// additive protocol compatibility; validate every field a typed consumer reads.
function fields<const S extends Rules>(rules: S): Guard<Fields<S>> {
  return (v): v is Fields<S> => record(v) && Object.entries(rules).every(([key, check]) => check(v[key]));
}
const countMap: Guard<Record<string, number>> = (v): v is Record<string, number> => record(v) && Object.values(v).every(integer);
const dispatch: Guard<DispatchState> = (v): v is DispatchState => readDispatchState(v) !== null;
const archiveResult: Guard<Dto["SessionArchiveResult"]> = (v): v is Dto["SessionArchiveResult"] => readArchiveResult(v) !== null;
const runtime: Guard<Dto["RuntimeMetadata"]> = (v): v is Dto["RuntimeMetadata"] => readRuntimeMetadata(v) !== undefined;
function closedFields<const S extends Rules>(rules: S): Guard<Fields<S>> {
  const matches = fields(rules);
  return (v): v is Fields<S> => matches(v) && Object.keys(v).every(key => Object.hasOwn(rules, key));
}
const childPosition = closedFields({ request_id: id, attempt_id: id, native: closedFields({
  thread_id: id, turn_id: id, root_thread_id: id, root_turn_id: id, parent_thread_id: optional(id),
}) });
const backend = oneOf("claude-code", "codex", "antigravity-cli");
const tier = optional(nullable(oneOf("default", "fast")));
const settings = { model: maybeText, reasoning_effort: maybeText, service_tier: tier };
const attachment: Guard<AttachmentMetadata> = fields({ id, filename: text, size: integer, mime_type: text });
const question: Guard<QuestionItem> = fields({ question: text, header: optional(text), multiSelect: optional(boolean),
  options: optional(nullable(array(fields({ label: text, description: optional(text) })))) });
const subagentDefinition = fields({ name: text, description: text, prompt: text, model: maybeText, tools: array(text) });
export const isAgentRead: Guard<Agent> = fields({
  id, name: text, description: text, avatar: maybeText, system_prompt: text, ...settings, credential_id: maybeText,
  backend, mcp_servers: array(text), tool_allow: text, tool_deny: text, subagents: array(subagentDefinition),
  is_system: boolean, archived: boolean, pinned: boolean, pin_order: maybeNumber,
  created_at: text, updated_at: text, active_session_count: integer,
});
type ApplicationHint = Omit<Application, "latest_build" | "writer_exit_unconfirmed"> & Partial<Pick<Application, "latest_build" | "writer_exit_unconfirmed">>;
const application: Guard<ApplicationHint> = fields({
  id, name: text, description: text, icon: maybeText, icon_src: maybeText,
  backend: optional(fields({ state: text, port: maybeNumber, error: maybeText, uptime_s: maybeNumber, log_tail: optional(array(text)) })),
  agent_id: maybeText, session_id: maybeText, app_dir: text, entrypoint: text, status: oneOf("building", "ready", "failed"),
  error: maybeText, deletion: optional(nullable(fields({ phase: oneOf("retiring", "files"), keep_files: boolean, error: maybeText }))),
  writer_exit_unconfirmed: optional(boolean),
  latest_build: optional(fields({ state: oneOf("building", "succeeded", "failed", "interrupted", "unconfirmed", "unknown"), request_id: maybeText, error: maybeText })),
  archived: boolean, created_at: text, updated_at: text, last_built_at: maybeText, pinned: boolean, pin_order: maybeNumber,
});
export const isSessionInfo: Guard<SessionInfo> = fields({
  id, name: text, working_dir: text, status: oneOf("idle", "running"), created_at: text,
  message_count: integer, transcript_integrity: oneOf("ok", "duplicate_seq"), claude_session_id: maybeText,
  credential_id: maybeText, agent_id: maybeText, origin: text, backend, ...settings,
  defaults_source: optional(nullable(oneOf("agent", "backend"))), configuration_version: integer,
  has_inputs: optional(nullable(boolean)),
  handoff_source: optional(nullable(isConversationHandoffSource)),
  parent_session_id: maybeText, delegation_request: maybeText, app_id: maybeText,
  can_steer: boolean, input_action: optional(nullable(isInputAction)), input_reason: optional(nullable(isInputReason)),
  can_observe_context: boolean, can_compact: boolean, compact_unavailable_reason: maybeText,
  can_fork: boolean, forked_from_session_id: maybeText, fork_after_seq: maybeNumber,
  fork_prefilled_prompt: maybeText, fork_revert_record: optional(nullable(fields({ ran: boolean, files: array(text),
    stash_ref: maybeText, status: text, refused_reason: maybeText, error: maybeText }))),
  fork_is_full_copy: boolean, acp_history_unverified: optional(nullable(array(id))), archived: boolean,
});
const terminalDisposition = oneOf("accepted", "duplicate", "steered", "closed", "unbound", "unavailable", "not_replayed", "stopped", "unknown");
export const isDelegation: Guard<Delegation & { work_id: string }> = fields({
  delegation_id: id, sub_session_id: id, parent_session_id: id, target_agent_id: id, target_agent_name: text,
  request: text, work_id: id, state: isDelegationState, phase: optional(nullable(isDelegationPhase)),
  created_at: text, finished_at: nullable(text), error: nullable(text),
  terminal_disposition: optional(nullable(terminalDisposition)), terminal_delivery_error: maybeText,
});
const inputIdentity = {
  version: oneOf(1), attempt_id: id, input_id: id, kind: oneOf("start", "steer", "compact"),
  connection_generation: maybeText, rpc_id: maybeText, thread_id: maybeText,
  state: oneOf("not_sent", "unknown", "accepted", "rejected"),
};
const codexInput: Guard<Dto["CodexNativeInputEvidence"]> = fields({
  ...inputIdentity, transport: oneOf("codex-app-server"), target_turn_id: maybeText, turn_id: maybeText,
  acceptance_source: optional(nullable(oneOf("start_response", "user_message", "steer_response", "compact_response", "compact_started"))),
  acknowledged: boolean,
  controller: oneOf("not_needed", "unknown", "confirmed"),
});
const acpInput: Guard<Dto["AcpNativeInputEvidence"]> = fields({
  ...inputIdentity, transport: oneOf("antigravity-acp"), owner_request_id: maybeText, stop_reason: maybeText,
  acceptance_source: optional(nullable(oneOf("prompt_response"))),
});
const nativeInput = (value: unknown): value is NonNullable<Dto["SubmissionExecution"]["native_inputs"]>[number] => {
  if (codexInput(value)) return true;
  if (!record(value) || !acpInput(value)) return false;
  if (["turn_id", "target_turn_id", "acknowledged", "controller"].some((key) => key in value)) return false;
  if (value.kind === "steer" && !(value.owner_request_id && value.connection_generation && value.thread_id)) return false;
  if (value.kind !== "steer" && value.owner_request_id != null && value.owner_request_id !== value.input_id) return false;
  if (value.state === "not_sent") return value.rpc_id == null && value.stop_reason == null && value.acceptance_source == null;
  if (!(value.rpc_id && value.thread_id && value.connection_generation)) return false;
  return value.state === "accepted"
    ? value.acceptance_source === "prompt_response" && !!value.stop_reason
    : value.acceptance_source == null;
};
const execution: Guard<Dto["SubmissionExecution"]> = fields({
  state: oneOf("pending", "running", "done", "withdrawn", "unknown"), delivery_state: oneOf("none", "confirmed", "unknown"),
  reason_code: maybeText, state_version: integer, updated_at: maybeText, execution_owner_request_id: id,
  recoverable_input: boolean, native_inputs: optional(array(nativeInput)),
});
const legacyAnswer: Guard<Dto["FinalAnswerRef"]> = fields({ thread_id: id, turn_id: id, message_seqs: optional(array(integer)) });
type SavedAnswer = NonNullable<Dto["TurnOutcome"]["final_answer"]>;
const finalAnswer: Guard<SavedAnswer> = (v): v is SavedAnswer =>
  record(v) && ("version" in v ? isVersionedAnswer(v) : legacyAnswer(v));
const compactResult: Guard<Dto["CompactResult"]> = fields({
  effect: oneOf("applied", "not_applied", "unknown"), reason: maybeText,
  connection_generation: maybeText, thread_id: maybeText, turn_id: maybeText, item_ids: optional(array(id)),
  command_completed: optional(nullable(boolean)), command_source: maybeText, request_returned: optional(nullable(boolean)),
});
const activity: Guard<Dto["AttemptActivity"]> = (v): v is Dto["AttemptActivity"] => readActivity(v) !== undefined;
const outcome: Guard<Pick<Dto["TurnOutcome"], "kind" | "operation" | "request_id" | "status" | "message" | "code" | "provider_code" | "recovery" | "final_answer" | "native_status" | "compact" | "ticket_supplement" | "activity">> = fields({
  kind: oneOf("outcome"), operation: oneOf("message", "compact"), request_id: id, status: oneOf("success", "failed", "interrupted"),
  message: maybeText, code: maybeText, provider_code: maybeText,
  recovery: optional(countMap), final_answer: optional(nullable(finalAnswer)), activity: optional(nullable(activity)),
  native_status: optional(nullable(oneOf("completed", "failed", "interrupted"))),
  compact: optional(nullable(compactResult)),
  ticket_supplement: optional(nullable(oneOf("adopted", "not_applied"))),
  recording_integrity: optional(oneOf("complete", "incomplete")), recording_issues: optional(countMap),
  recording_locations: optional(array(record)),
});
const recovery = fields({ kind: oneOf("recovery"), request_id: id, phase: oneOf("diagnostic", "retrying", "recovered"),
  activity: optional(nullable(activity)),
  code: text, message: text, attempt: optional(nullable(integer)), maximum: optional(nullable(integer)), delay: maybeNumber,
  risk: optional(nullable(oneOf(...resumeRisks))), blocking_request_id: maybeText, blocking_attempt_id: maybeText,
  missing_evidence: optional(array(isResumeEvidence)), read_budget_exceeded: optional(boolean) });
const legacyOr = <T,>(check: Guard<T>): Guard<string | T | null> => (v): v is string | T | null => v === null || text(v) || check(v);

const envelope = { session_id: optional(id), seq: optional(nullable(integer)), created_at: maybeText,
  body_state: optional(oneOf("inline", "preview")), detail_ref: maybeText, identity_unavailable: optional(boolean),
  tool_preview_omitted: optional(array(oneOf("content", "tool_input"))),
  tool_receipt_deferred: optional((value): value is true => value === true),
  runtime_metadata: optional(nullable(runtime)), tool_input: optional(nullable(record)),
  request_id: maybeText, attempt_id: maybeText, work_id: maybeText };
const inSession = { session_id: id };
const diagnostic = { content: optional(nullable(text)), message: maybeText };
function event<const K extends string, const S extends Rules>(type: K, rules: S) {
  return { type, matches: fields({ ...envelope, type: oneOf(type), ...rules }) };
}
const definitions = [
  event("pong", { probe_id: positive }),
  event("reader_busy", {}),
  event("browser_unavailable", { message: text, detail_ref: maybeText, root_text: optional(isRootRange) }),
  event("context_state", { ...inSession, generation: id,
    context_state: ((value: unknown): value is ContextState | null => readContextState(value) !== undefined) }),
  event("submission", { ...inSession, client_request_id: id, accepted: boolean, message: maybeText, code: maybeText,
    canonical_request_id: maybeText, canonical_client_request_id: maybeText,
    state: optional(nullable(oneOf("unknown"))), execution: optional(execution) }),
  event("command_receipt", { ...inSession, client_command_id: id, operation: oneOf("interrupt", "answer_question", "snooze_question", "cancel_compact"),
    accepted: boolean, message: maybeText, code: maybeText }),
  event("attempt_started", { ...inSession, request_id: id, attempt_id: id,
    dispatch_order: optional(fields({ generation: id, revision: integer })) }),
  event("dispatch_state", { ...inSession, dispatch_state: dispatch }),
  event("queued", { ...inSession, dispatch_state: dispatch }),
  event("dequeued", { ...inSession, dispatch_state: dispatch }),
  event("recording_failed", { ...inSession, dispatch_state: optional(dispatch), message: maybeText }),
  event("delivery_notice", { ...inSession, ...diagnostic }),
  event("assistant_delta", { ...inSession, content: text, root_text: optional(isRootRange) }),
  event("assistant_text", { ...inSession, content: text, root_text: optional(isRootRange) }),
  event("native_compaction", { ...inSession, seq: integer, runtime_metadata: runtime, content: isAcpCompactionPatch }),
  event("assistant_thinking", { ...inSession, content: text }),
  event("hidden_record", { ...inSession, seq: integer, record_type: oneOf("thinking", "tool_progress"),
    role: oneOf("assistant", "tool") }),
  event("assistant_thinking_delta", { ...inSession, content: text, runtime_metadata: runtime,
    tool_input: fields({ provider: oneOf("antigravity-cli"), thinking_block_id: id }) }),
  event("subagent", { ...inSession, task_id: id, card_id: maybeText, native_thread_id: maybeText, native_turn_id: maybeText,
    display_truncated: optional(boolean), acp_subagent_invocation: optional(boolean),
    acp_type: optional(text), acp_root: optional(id), acp_dispatch: optional(array(id)),
    acp_dispatch_call: optional(id),
    parent_thread_id: maybeText, tool_call_id: maybeText, tool_use_id: maybeText, agent_path: maybeText,
    status: optional(oneOf("running", "completed", "failed", "cancelled", "interrupted", "unknown")), stop_reason: maybeText,
    name: optional(text), description: optional(text), prompt: optional(text), summary: optional(text), steps: optional(array(text)),
    tokens: maybeNumber, tool_uses: maybeNumber, duration_ms: maybeNumber }),
  event("tool_use", { ...inSession, tool: id, input: nullable(record), tool_use_id: maybeText }),
  event("tool_result", { ...inSession, output: optional(legacyOr(record)), tool: maybeText, tool_use_id: maybeText, is_error: optional(boolean),
    native_item_type: optional(oneOf("fileChange")) }),
  event("tool_patch", { ...inSession, seq: integer, runtime_metadata: runtime, tool_use_id: maybeText,
    tool: maybeText, tool_patch_omitted: optional(array(oneOf(...toolPatchFields))),
    content: isToolPatchShape }),
  event("question_request", { ...inSession, question_id: id, questions: array(question), form: optional(isAcpForm), deadline: maybeText,
    message_seq: optional(nullable(integer)),
    interaction_policy: optional(nullable(oneOf("human", "unattended"))), wait_mode: optional(nullable(oneOf("blocking", "optional", "mcp"))),
    snoozed: optional(nullable(boolean)) }),
  event("question_snoozed", { ...inSession, question_id: id, deadline: nullable(text), snoozed: boolean }),
  event("question_answer", { ...inSession, question_id: id, content: text }),
  event("question_closed", { ...inSession, question_id: id, message: text, reason: maybeText }),
  event("status", { ...inSession, status: oneOf("idle", "running"), can_steer: optional(boolean),
    input_action: optional(isInputAction), input_reason: optional(nullable(isInputReason)),
    generation: optional(id), revision: optional(integer) }),
  event("result", { ...inSession, content: optional(legacyOr(outcome)), message: maybeText, is_error: optional(boolean),
    cost: maybeNumber, claude_session_id: maybeText, code: maybeText,
    terminal: optional(boolean), answer_promotions: optional(orderedAnswerSequences) }),
  event("recovery", { ...inSession, content: optional(legacyOr(recovery)), message: maybeText }),
  event("steered", { ...inSession, content: text }),
  event("user_message", { ...inSession, content: text, attachments: optional(nullable(array(attachment))) }),
  event("error", { message: text, code: maybeText }),
  event("wiki_job_changed", { ...inSession, vault_id: id, job_id: id, state_version: positive }),
  event("bg_started", { ...inSession, task_id: id, command: text, description: maybeText, started_at: text,
    idle_timeout_seconds: maybeNumber, timeout_seconds: maybeNumber }),
  event("bg_completed", { ...inSession, task_id: id, status: oneOf("completed", "failed", "cancelled", "interrupted"),
    exit_code: maybeNumber, truncated: optional(boolean), completed_at: nullable(text),
    idle_timeout_seconds: maybeNumber, timeout_seconds: maybeNumber, stop_reason: maybeText }),
  event("bg_delivery", { ...inSession, task_id: id, delivery_disposition: optional(nullable(oneOf("stopped", "unknown"))), delivery_error: maybeText }),
  event("delegation_started", { ...inSession, delegation_id: id, work_id: id }),
  event("delegation_delivery", { ...inSession, delegation: isDelegation }),
  event("schedules_changed", {}),
  event("connector_installations_changed", {}),
  event("application_created", { application, application_id: optional(id) }),
  event("application_updated", { application, application_id: optional(id) }),
  event("application_archived", { application_id: optional(id), application: optional(application) }),
  event("application_deleted", { application_id: id }),
  event("agent_created", { agent: isAgentRead, agent_id: optional(id) }),
  event("agent_updated", { agent: isAgentRead, agent_id: optional(id) }),
  event("agent_archived", { agent_id: id, agent: optional(isAgentRead) }),
  event("agent_deleted", { agent_id: id }),
  event("session_created", { ...inSession, session: optional(isSessionInfo) }),
  event("session_unarchived", { ...inSession, session: isSessionInfo, dispatch_state: optional(dispatch) }),
  event("session_archived", { old_session_id: id, new_session_id: optional(nullable(id)), name: optional(text), ...settings,
    dispatch_state: optional(dispatch), archive_result: optional(archiveResult) }),
  event("session_forked", { fork_session_id: id }),
  event("session_deleted", inSession),
];

export type WsEvent = Value<typeof definitions[number]["matches"]>;
export type ApplicationEvent = Extract<WsEvent, { type: `application_${string}` }>;
export type WsDecodeResult = { kind: "event"; event: WsEvent } | { kind: "unknown"; type: string } | { kind: "invalid"; type: string | null };

function identitiesAgree(data: WsEvent): boolean {
  if ((data.type === "result" || data.type === "recovery") && data.content && typeof data.content !== "string") {
    if (data.request_id != null && data.request_id !== data.content.request_id) return false;
    if (data.content.activity && data.content.activity.attempt_id !== data.attempt_id) return false;
  }
  switch (data.type) {
    case "hidden_record":
      // A continuity proof has a closed shape. Never admit a display payload.
      return data.role === (data.record_type === "thinking" ? "assistant" : "tool") &&
        Object.keys(data).every(key => ["type", "session_id", "seq", "record_type", "role"].includes(key) ||
          key === "runtime_metadata" && data.record_type === "thinking" && childPosition(data.runtime_metadata) &&
          data.runtime_metadata.native.thread_id !== data.runtime_metadata.native.root_thread_id);
    case "browser_unavailable":
      return !data.root_text || data.identity_unavailable === true && data.runtime_metadata == null &&
        validRootPlaceholder(data.session_id, data.seq, data.detail_ref, data.root_text);
    case "assistant_delta":
    case "assistant_text": {
      const span = data.root_text;
      if (!span) return true;
      if (!rootSourceMatches(data.runtime_metadata, span) || !validRootContent(data.content, span) ||
          data.request_id !== span.request_id || data.attempt_id !== span.attempt_id) return false;
      const purpose = data.runtime_metadata?.record?.text_purpose;
      return data.type === "assistant_delta" ? data.seq == null && purpose == null :
        (purpose === "progress" || purpose === "final_answer") &&
        integer(data.seq) && span.start === 0 && data.tool_input?.root_block_seq === span.block_seq &&
        !data.tool_input.acp_session_message && (!span.truncated || data.body_state === "preview");
    }
    case "submission":
      return !data.accepted || id(data.request_id);
    case "application_archived":
      return !!(data.application_id || data.application?.id) &&
        (data.application_id === undefined || data.application === undefined || data.application_id === data.application.id);
    case "application_created":
    case "application_updated":
      return data.application_id === undefined || data.application_id === data.application.id;
    case "agent_created":
    case "agent_updated":
      return data.agent_id === undefined || data.agent_id === data.agent.id;
    case "agent_archived":
      return data.agent === undefined || data.agent_id === data.agent.id && data.agent.archived;
    case "session_archived":
      return data.new_session_id !== data.old_session_id &&
        (!data.archive_result || data.archive_result.old_session_id === data.old_session_id &&
          (data.new_session_id === undefined || data.archive_result.new_session_id === data.new_session_id));
    case "session_created":
      return !data.session || data.session.id === data.session_id && !data.session.archived;
    case "session_unarchived":
      return data.session.id === data.session_id && !data.session.archived;
    case "delegation_delivery":
      return data.delegation.parent_session_id === data.session_id;
    case "result": {
      const { content, runtime_metadata: metadata, answer_promotions: promotions } = data;
      if (!content || typeof content === "string") return promotions === undefined && metadata?.record === undefined;
      const answer = content.final_answer;
      const versioned = answer && "version" in answer ? answer : undefined;
      if (metadata?.record === undefined && !versioned) return promotions === undefined;
      if (data.terminal !== true || data.request_id !== content.request_id || data.attempt_id !== metadata?.attempt_id ||
          !versionedTerminalBinds(content, data.seq, metadata, data.tool_input)) return false;
      if (!versioned || !usesAnswerPromotions(versioned)) return promotions === undefined;
      return promotions?.length === versioned.message_seqs.length &&
        promotions.every((bodySeq, index) => bodySeq === versioned.message_seqs[index]);
    }
    case "delivery_notice":
      return data.content != null || data.message != null;
    case "tool_patch":
      return validVersionedTool({ ...data, role: "tool", tool_use_id: data.tool_use_id ?? undefined,
        tool_input: data.tool_input ?? undefined, created_at: data.created_at ?? undefined }) &&
        (data.request_id == null || data.request_id === data.runtime_metadata.request_id) &&
        (data.attempt_id == null || data.attempt_id === data.runtime_metadata.attempt_id);
    case "assistant_thinking_delta":
      return data.seq == null && data.content.length <= 16 * 1024 &&
        thinkingItemKey(data.runtime_metadata, data.tool_input.thinking_block_id) !== undefined;
    default:
      return true;
  }
}

/** The single decode boundary, shared by direct consumers and socket receipts. */
export function decodeWsEvent(value: unknown): WsDecodeResult {
  if (!record(value) || !text(value.type)) return { kind: "invalid", type: null };
  const definition = definitions.find((entry) => entry.type === value.type);
  if (!definition) return { kind: "unknown", type: value.type };
  if (!definition.matches(value)) return { kind: "invalid", type: value.type };
  if (!identitiesAgree(value)) return { kind: "invalid", type: value.type };
  return { kind: "event", event: value };
}
