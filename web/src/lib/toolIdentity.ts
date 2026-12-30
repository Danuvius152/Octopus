import type { RuntimeMetadata, ToolReceipt } from "../api";
import type { Message } from "../stores/sessionStore";
import type { MessageInput } from "./turnOutcome";
import { projectVersionedToolRows, savedToolRowKey, validVersionedTool, versionedToolOrigin } from "./versionedTool";

export type AttemptIdentity = Pick<RuntimeMetadata, "request_id" | "attempt_id">;

/** WS envelopes and persisted rows carry the same attempt in different fields. */
export function readAttemptIdentity(value: unknown): AttemptIdentity | undefined {
  if (!value || typeof value !== "object") return undefined;
  const row = value as Record<string, unknown>;
  const input = row.tool_input as Record<string, unknown> | null | undefined;
  for (const candidate of [row.runtime_metadata, value, input?.attempt_context]) {
    if (!candidate || typeof candidate !== "object") continue;
    const identity = candidate as Record<string, unknown>;
    if (typeof identity.request_id === "string" && identity.request_id &&
        typeof identity.attempt_id === "string" && identity.attempt_id) {
      return { request_id: identity.request_id, attempt_id: identity.attempt_id };
    }
  }
}

export function sameAttempt(a: AttemptIdentity | undefined, b: AttemptIdentity | undefined): boolean {
  return Boolean(a && b && a.request_id === b.request_id && a.attempt_id === b.attempt_id);
}

export function readRuntimeMetadata(value: unknown): RuntimeMetadata | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return undefined;
  const data = value as RuntimeMetadata;
  return [data.request_id, data.attempt_id].every((id) => typeof id === "string" && id.length > 0) &&
    (data.tool_call_id == null || typeof data.tool_call_id === "string" && data.tool_call_id.length > 0) &&
    (data.native == null || [data.native.thread_id, data.native.turn_id,
      data.native.root_thread_id, data.native.root_turn_id].every((id) => typeof id === "string" && id.length > 0) &&
      (data.native.item_id == null || typeof data.native.item_id === "string" && data.native.item_id.length > 0))
    ? data : undefined;
}

type UsableReceipt =
  | { kind: "bg"; task_id: string }
  | { kind: "delegation"; delegation_id: string; work_id: string };

function isUsableReceipt(receipt: ToolReceipt | null | undefined): receipt is UsableReceipt {
  if (receipt?.kind === "bg") return typeof receipt.task_id === "string" && receipt.task_id.length > 0;
  return receipt?.kind === "delegation" && typeof receipt.delegation_id === "string" && receipt.delegation_id.length > 0 &&
    typeof receipt.work_id === "string" && receipt.work_id.length > 0;
}

function legacyToolKey(identity: RuntimeMetadata): string {
  const source = identity.native;
  return JSON.stringify([identity.request_id, identity.attempt_id, identity.tool_call_id,
    source?.root_thread_id, source?.root_turn_id, source?.thread_id, source?.turn_id, source?.item_id]);
}

/** A whole-row read must still identify its side of the projected call. */
export function toolReadKey(row: MessageInput) {
  const identity = readRuntimeMetadata(row.runtime_metadata);
  if (identity?.record !== undefined) return savedToolRowKey(row);
  if (identity?.tool_call_id && (row.type === "tool_use" || row.type === "tool_result")) {
    return JSON.stringify([row.seq, row.role, row.type, legacyToolKey(identity)]);
  }
}

function record(value: unknown): Record<string, unknown> | undefined {
  if (value && typeof value === "object" && !Array.isArray(value)) return value as Record<string, unknown>;
}

export function nativeToolSource(message: Message) {
  const meta = readRuntimeMetadata(message.runtime_metadata);
  const savedSource = meta?.record?.source;
  return meta?.native ?? (savedSource?.kind === "codex" && versionedToolOrigin(meta) ? savedSource : undefined);
}

export function nativeToolItem(message: Message) {
  const source = nativeToolSource(message);
  if (!source?.item_id) return;
  const input = message.tool_input;
  let item = record(input?.native_item);
  if (!item) {
    let params = input;
    if (!params && message.type === "tool_result" && message.content?.startsWith("{") &&
      message.content.length <= 16 * 1024 && message.tool_name) {
      try { params = record(JSON.parse(message.content)); } catch { return; }
    }
    if (params?.threadId !== source.thread_id || params.turnId !== source.turn_id) return;
    item = record(params.item);
  }
  if (item?.id === source.item_id) return item;
}

function isAssistantAction(message: Message) {
  const kind = nativeToolItem(message)?.type;
  return message.tool_name?.startsWith("subagent:") || kind === "collabAgentToolCall" || kind === "subAgentActivity";
}

/** Join after paging, without changing saved sequence numbers or receipt ownership. */
export function projectToolRows(messages: Message[]): Message[] {
  const rows = projectVersionedToolRows(messages);
  const calls = new Map<string, Message[]>();
  for (const row of rows) {
    if (row.type !== "tool_use" && row.type !== "tool_result" || row.seq === undefined || row.identity_unavailable) continue;
    const identity = readRuntimeMetadata(row.runtime_metadata);
    if (!identity?.tool_call_id || identity.record !== undefined) continue;
    const key = legacyToolKey(identity);
    const members = calls.get(key);
    if (members) members.push(row);
    else calls.set(key, [row]);
  }
  const paired = new Map<Message, Message>();
  const hidden = new Set<Message>();
  for (const members of calls.values()) {
    const [call, result] = members;
    if (members.length !== 2 || call.type !== "tool_use" || result.type !== "tool_result" || call.seq! >= result.seq!) continue;
    // The assistant activity group owns the individual actions and receipts.
    if (members.some(isAssistantAction)) continue;
    paired.set(call, { ...call, tool_output_message: result });
    hidden.add(result);
  }
  return paired.size ? rows.flatMap(row => hidden.has(row) ? [] : [paired.get(row) ?? row]) : rows;
}

const toolResultsByTranscript = new WeakMap<Message[], Map<string, Message | null>>();

function toolResults(messages: Message[]) {
  let results = toolResultsByTranscript.get(messages);
  if (!results) {
    results = new Map();
    const openings = new Set<string>();
    for (const row of messages) {
      if (row.type !== "tool_result" && row.type !== "tool_use") continue;
      const identity = readRuntimeMetadata(row.runtime_metadata);
      if (!identity?.tool_call_id || identity.record !== undefined) continue;
      const key = legacyToolKey(identity);
      if (results.has(key) || row.identity_unavailable) results.set(key, null);
      else if (row.type === "tool_result") results.set(key, row);
      else if (openings.has(key)) results.set(key, null);
      else openings.add(key);
    }
    toolResultsByTranscript.set(messages, results);
  }
  return results;
}

/** One projection for live, snapshot and paged tool messages; provider IDs grant no association. */
export function projectToolCall(message: Message, messages: Message[] | undefined) {
  const identity = readRuntimeMetadata(message.runtime_metadata);
  const versioned = identity?.record !== undefined;
  const origin = versionedToolOrigin(identity);
  const settled = message.type === "tool_result" ? message : message.tool_output_message;
  const result = versioned
    ? (origin && settled?.type === "tool_result" && validVersionedTool(settled) &&
        versionedToolOrigin(settled.runtime_metadata) === origin ? settled : undefined)
    : identity?.tool_call_id && messages ? toolResults(messages).get(legacyToolKey(identity)) : undefined;
  const receipt = result?.runtime_metadata?.receipt ?? (!versioned && result !== null ? identity?.receipt : undefined);
  return {
    toolCallId: identity?.tool_call_id,
    result: result ?? undefined,
    failed: Boolean(result?.is_error),
    receipt: !message.identity_unavailable && !result?.tool_receipt_deferred &&
      !result?.is_error && isUsableReceipt(receipt) ? receipt : undefined,
  };
}

export function projectBgTaskId(message: Message, messages: Message[] | undefined) {
  if (message.type !== "tool_use" && message.type !== "tool_result") return;
  if (!message.runtime_metadata?.record && (message.type !== "tool_use" || message.tool_name !== "mcp__bg__run")) return;
  const receipt = projectToolCall(message, messages).receipt;
  if (receipt?.kind === "bg") return receipt.task_id;
}

export function representedBgTaskIds(messages: Message[] | undefined): Set<string> {
  const ids = new Set<string>();
  for (const message of projectVersionedToolRows(messages ?? [])) {
    const taskId = projectBgTaskId(message, messages);
    if (taskId) ids.add(taskId);
  }
  return ids;
}
