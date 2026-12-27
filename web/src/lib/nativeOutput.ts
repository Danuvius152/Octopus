import type { RuntimeMetadata } from "../api";
import type { Message, StreamingItem, SubagentRun } from "../stores/sessionStore";
import { projectAcpCompactions } from "./acpCompaction";
import type { MessageInput } from "./turnOutcome";
import { projectToolRows, readRuntimeMetadata, sameAttempt } from "./toolIdentity";
import { isVersionedToolOpening, versionedToolOrigin } from "./versionedTool";

export function nativeItemKey(value: unknown): string | undefined {
  const identity = readRuntimeMetadata(value);
  const recorded = identity?.record?.source;
  const source = recorded?.kind === "codex" ? recorded : identity?.native;
  if (!identity || !source?.item_id) return undefined;
  return JSON.stringify([identity.request_id, identity.attempt_id, source.thread_id, source.turn_id, source.item_id]);
}

export function isNativeChild(value: RuntimeMetadata | null | undefined): boolean {
  if (value?.record?.work) return true;
  return Boolean(value?.native && value.native.thread_id !== value.native.root_thread_id);
}

export function nativeWorkKey(value: unknown, thread?: unknown, turn?: unknown): string | undefined {
  const identity = readRuntimeMetadata(value);
  if (!identity) return;
  const card = identity.record?.work?.card_id;
  if (typeof card === "string" && card && identity.record?.version === 1) {
    return JSON.stringify(["work", identity.request_id, identity.attempt_id, card]);
  }
  const source = identity.native;
  if (source && source.thread_id === thread && source.turn_id === turn && source.thread_id !== source.root_thread_id) {
    return JSON.stringify(["child", identity.request_id, identity.attempt_id, source.root_thread_id,
      source.root_turn_id, thread, turn]);
  }
}

export function parentHelperKey(value: unknown, call?: unknown): string | undefined {
  const identity = readRuntimeMetadata(value);
  const id = call ?? identity?.tool_call_id;
  if (identity && typeof id === "string" && id) {
    return JSON.stringify(["tool", identity.request_id, identity.attempt_id, id]);
  }
}

type CardIdentity = Pick<SubagentRun, "runtime_metadata" | "card_id" | "tool_call_id" |
  "task_id" | "native_thread_id" | "native_turn_id" | "parent_thread_id">;

function observedCardKey(run: CardIdentity): string | undefined {
  const identity = readRuntimeMetadata(run.runtime_metadata);
  if (!identity) return;
  if (identity.record?.work) return nativeWorkKey(identity);
  const source = identity.native;
  const thread = run.native_thread_id;
  if (!source || !run.card_id || !thread || thread === source.root_thread_id) return;
  const bound = source.thread_id === thread && source.turn_id === run.native_turn_id;
  const pending = !run.native_turn_id && source.item_id && source.thread_id === run.parent_thread_id &&
    source.thread_id !== thread && run.task_id === thread;
  if (!bound && !pending) return;
  const linked = identity.tool_call_id && identity.tool_call_id === run.tool_call_id;
  if (linked || verifiedAppServerCard(run, identity)) {
    return JSON.stringify(["native-card", identity.request_id, identity.attempt_id,
      source.root_thread_id, source.root_turn_id, thread, run.card_id]);
  }
  if (bound) return nativeWorkKey(identity, thread, run.native_turn_id);
}

/** The card may originate from a child turn or from a parent item, before a call ID is known. */
function verifiedAppServerCard(run: CardIdentity, identity: RuntimeMetadata): boolean {
  const source = identity.native;
  if (!run.card_id?.startsWith("[") || !source) return false;
  try {
    const card: unknown = JSON.parse(run.card_id);
    if (!Array.isArray(card)) return false;
    if (card.length === 4) return card[0] === identity.request_id && card[1] === identity.attempt_id &&
      card[2] === run.native_thread_id && card[2] === source.thread_id &&
      card[3] === run.native_turn_id && card[3] === source.turn_id;
    if (card.length !== 6 || !run.parent_thread_id) return false;
    const [request, attempt, child, parent, turn, item] = card;
    return request === identity.request_id && attempt === identity.attempt_id && child === run.native_thread_id &&
      parent === run.parent_thread_id && typeof turn === "string" && !!turn && typeof item === "string" && !!item &&
      (run.native_turn_id ? parent === source.parent_thread_id :
        parent === source.thread_id && turn === source.turn_id && item === source.item_id);
  } catch {
    return false;
  }
}

export function subagentCacheKey(run: CardIdentity): string | undefined {
  const work = observedCardKey(run) ?? nativeWorkKey(run.runtime_metadata, run.native_thread_id, run.native_turn_id);
  if (work) return work;
  const identity = readRuntimeMetadata(run.runtime_metadata);
  if (identity && run.card_id) return JSON.stringify(["card", identity.request_id, identity.attempt_id, run.card_id]);
  const parent = parentHelperKey(identity, run.tool_call_id);
  if (parent && run.tool_call_id) return JSON.stringify([parent, run.task_id]);
  return run.card_id || run.tool_call_id || undefined;
}

export function nativeCardId(row: Message): string | undefined {
  const id = row.runtime_metadata?.record?.work?.card_id ?? row.tool_input?.card_id;
  return typeof id === "string" && id ? id : undefined;
}

function cardIdentity(row: Message): CardIdentity {
  const fields = row.tool_input as Partial<SubagentRun> | undefined;
  const cardId = nativeCardId(row);
  const native = row.runtime_metadata?.native;
  const thread = fields?.native_thread_id === undefined && isNativeChild(row.runtime_metadata)
    ? native?.thread_id : fields?.native_thread_id;
  const turn = fields?.native_turn_id === undefined && native?.thread_id === thread ? native?.turn_id : fields?.native_turn_id;
  return { task_id: fields?.task_id ?? "", card_id: cardId, tool_call_id: fields?.tool_call_id,
    runtime_metadata: row.runtime_metadata, native_thread_id: thread, native_turn_id: turn,
    parent_thread_id: fields?.parent_thread_id };
}

export function nativeCardKey(row: Message): string | undefined {
  const run = cardIdentity(row);
  const observed = observedCardKey(run);
  if (observed) return observed;
  if (run.card_id && row.seq !== undefined && !acpInvocationCall(row)) {
    return JSON.stringify(["saved", row.seq, run.card_id]);
  }
  return subagentCacheKey(run);
}

export function nativeCardMountKey(row: Message): string | undefined {
  return row.helper_mount_key ?? nativeCardKey(row);
}

export function thinkingItemKey(value: unknown, block: unknown): string | undefined {
  const identity = readRuntimeMetadata(value);
  const record = identity?.record;
  const source = record?.source;
  if (!identity || identity.native != null || typeof block !== "string" || !block || block.length > 128 ||
      record?.version !== 1 || record.text_purpose != null || record.observation != null ||
      (source?.kind !== "acp" && source?.kind !== "agy_transcript") ||
      typeof source.session_id !== "string" || !source.session_id ||
      typeof source.root_session_id !== "string" || !source.root_session_id ||
      (source.session_id !== source.root_session_id) !== Boolean(record.work?.card_id) ||
      Object.hasOwn(source, "turn_id")) return;
  return JSON.stringify(["thinking", identity.request_id, identity.attempt_id, source.root_session_id,
    source.session_id, source.input_group_id ?? null, record.work?.card_id ?? null, block]);
}

type StreamingItems = Record<string, StreamingItem>;
const EMPTY_STREAMING_ITEMS: StreamingItems = {};
const previewsBySnapshot = new WeakMap<StreamingItems, { root: StreamingItems; work: Map<string, StreamingItems> }>();

function streamingGroups(items: StreamingItems) {
  const cached = previewsBySnapshot.get(items);
  if (cached) return cached;
  const root: StreamingItems = {};
  const work = new Map<string, StreamingItems>();
  for (const [key, item] of Object.entries(items)) {
    const metadata = item.runtime_metadata;
    if (!isNativeChild(metadata)) root[key] = item;
    const owner = nativeWorkKey(metadata, metadata.native?.thread_id, metadata.native?.turn_id);
    if (owner) {
      let group = work.get(owner);
      if (!group) work.set(owner, group = {});
      group[key] = item;
    }
  }
  const groups = { root, work };
  previewsBySnapshot.set(items, groups);
  return groups;
}

export function nativeWorkPreviews(items: StreamingItems | undefined, work: string | undefined): StreamingItems {
  return (items && work ? streamingGroups(items).work.get(work) : undefined) ?? EMPTY_STREAMING_ITEMS;
}

export function nativeRootPreviews(items: StreamingItems | undefined): StreamingItems {
  return items ? streamingGroups(items).root : EMPTY_STREAMING_ITEMS;
}

const OBSERVED_CARD_PREFIX = "observed:";

interface NativeHistory {
  statuses: Map<string, Message[]>;
  statusKeys: Map<string, Set<string>>;
  work: Map<string, Message[]>;
  answers: Map<string, Message[]>;
}

// The store replaces a saved window on append, prepend or refresh. Cards share
// its derived index for as long as that exact array can still be read.
const nativeHistories = new WeakMap<Message[], NativeHistory>();

function groupRow<Key>(groups: Map<Key, Message[]>, key: Key, message: Message) {
  const group = groups.get(key);
  if (group) group.push(message);
  else groups.set(key, [message]);
}

function nativeHistory(messages: Message[]): NativeHistory {
  const indexed = nativeHistories.get(messages);
  if (indexed) return indexed;
  const history: NativeHistory = { statuses: new Map(), statusKeys: new Map(), work: new Map(), answers: new Map() };
  for (const message of messages) {
    const identity = message.runtime_metadata;
    if (message.type === "native_subagent") {
      const key = nativeCardKey(message);
      const card = nativeCardId(message);
      if (key && card) {
        groupRow(history.statuses, key, message);
        const keys = history.statusKeys.get(card);
        if (keys) keys.add(key);
        else history.statusKeys.set(card, new Set([key]));
      }
    }
    const key = nativeWorkKey(identity, identity?.native?.thread_id, identity?.native?.turn_id);
    if (key && isNativeChild(identity)) {
      groupRow(history.work, key, message);
      if (message.type === "text" && !message.identity_unavailable &&
          (message.role === "assistant" || acpMessagePartKey(message))) groupRow(history.answers, key, message);
    }
  }
  nativeHistories.set(messages, history);
  return history;
}

export function nativeWorkRows(messages: Message[] | undefined, work?: string): Message[] {
  return messages && work ? nativeHistory(messages).work.get(work) ?? [] : [];
}

function statusKey(history: NativeHistory, cardId: string, owner?: string, cacheKey?: string) {
  const keys = history.statusKeys.get(cardId);
  return owner ?? cacheKey ?? (keys?.size === 1 ? keys.values().next().value : undefined);
}

/** Keep row references so a shallow subscription survives unrelated appends.
 * Pending statuses may still carry the parent's source before child binding. */
export function nativeCardRows(messages: Message[] | undefined, cardId: string | undefined,
  cached?: SubagentRun, owner?: string, boundWork?: string): Message[] {
  if (!messages || !cardId) return [];
  const history = nativeHistory(messages);
  const key = statusKey(history, cardId, owner, cached && subagentCacheKey(cached));
  const statuses = key && history.statuses.get(key) || [];
  const latest = statuses.at(-1);
  const subject = latest && cardIdentity(latest);
  const work = boundWork ?? (subject && nativeWorkKey(subject.runtime_metadata, subject.native_thread_id, subject.native_turn_id))
    ?? (cached && nativeWorkKey(cached.runtime_metadata, cached.native_thread_id, cached.native_turn_id))
    ?? (cardId.startsWith(OBSERVED_CARD_PREFIX) ? cardId.slice(OBSERVED_CARD_PREFIX.length) : key);
  const rows = nativeWorkRows(messages, work);
  if (!statuses.length) return rows;
  return rows.length ? [...statuses, ...rows.filter((row) => row.type !== "native_subagent")] : statuses;
}

function nativeAnswerRows(messages: Message[], run: SubagentRun): Message[] | undefined {
  const key = nativeWorkKey(run.runtime_metadata, run.native_thread_id, run.native_turn_id);
  const rows = key ? nativeHistory(messages).answers.get(key) : undefined;
  if (!rows || run.runtime_metadata?.record?.source.kind !== "acp") return rows;
  // Participant-only patches can change attribution without changing the body.
  return projectAcpSessionMessages(rows).filter(isChildOutput);
}

/** Check direction only after folding the participants of the displayed message. */
export function isChildOutput(row: Message) {
  if (row.type !== "text" || row.identity_unavailable) return false;
  if (row.role === "assistant") return true;
  const source = row.runtime_metadata?.record?.source;
  const patch = acpSessionPatch(row);
  return source?.kind === "acp" && source.session_id !== source.root_session_id &&
    patch?.sender_session_id === source.session_id && patch.recipient_session_id !== source.session_id;
}

type NativeAnswerPart = { text: string; final?: boolean } & (
  { source: "saved"; message: Message } | { source: "preview"; key: string } | { source: "summary" }
);

const NATIVE_ANSWER_SEPARATOR = "\n\n";

// Legacy Codex and Claude can both be attached to a parent tool without
// a native thread. Only Claude's completed summary is an answer.
export function classicHelper(run?: SubagentRun, parentTool?: string) {
  return !parentTool?.startsWith("subagent:") && !run?.native_thread_id && !run?.runtime_metadata?.native &&
    !run?.runtime_metadata?.record && !run?.acp_subagent_invocation;
}

export function nativeAnswer(run: SubagentRun, workPreviews: StreamingItems | undefined, messages?: Message[],
  classic = classicHelper(run)) {
  const collected = messages && nativeAnswerRows(messages, run)?.filter(row => row.content?.trim());
  const parts: NativeAnswerPart[] = collected?.length
    ? collected.map((message) => {
      const native = message.runtime_metadata?.native;
      const final = !!(!message.identity_unavailable && native?.item_id && native.phase === "final_answer" && message.seq != null &&
        native.thread_id !== native.root_thread_id && message.content?.trim());
      return { source: "saved" as const, message, text: message.content ?? "", final };
    })
    : [];
  if (run.summary?.trim() && run.runtime_metadata?.record?.source.kind !== "acp") {
    parts.push({ source: "summary", text: run.summary, final: classic && run.status === "completed" });
  }
  for (const [key, item] of Object.entries(workPreviews ?? EMPTY_STREAMING_ITEMS)) {
    if (item.content.trim() && item.kind !== "thinking") parts.push({ source: "preview", key, text: item.content });
  }
  // ACP keeps the first occurrence for display order, but an append can
  // make an earlier message the most recent activity.
  let latest: NativeAnswerPart | undefined;
  let textSeq = -1;
  for (const part of parts) {
    if (part.source === "saved") {
      const seq = part.message.acpMessageParts?.at(-1)?.seq ?? part.message.seq ?? -1;
      if (seq < textSeq) continue;
      textSeq = seq;
    } else if (part.source === "summary" && latest) continue;
    latest = part;
  }
  const work = nativeWorkKey(run.runtime_metadata, run.native_thread_id, run.native_turn_id);
  const newerTool = run.status === "running" && latest?.source !== "preview" &&
    nativeWorkRows(messages, work).some(row => (row.seq ?? -1) > textSeq &&
      (row.type === "tool_use" || row.type === "tool_result"));
  const finals = parts.filter(part => part.final);
  const collapsed = run.status !== "running" && (run.status === "completed" || finals.length) ? finals :
    latest && !newerTool ? [latest] : [];
  return { ...positionAnswer([...finals, ...parts.filter(part => !part.final)]),
    collapsed: positionAnswer(collapsed), confirmed: finals.length > 0 };
}

function positionAnswer(parts: NativeAnswerPart[]) {
  let offset = 0;
  const occurrences = new Map<string, number>();
  const positioned = parts.map((part, index) => {
    const separator = index ? NATIVE_ANSWER_SEPARATOR : "";
    offset += separator.length;
    const start = offset;
    offset += part.text.length;
    const item = part.source === "preview" ? part.key : part.source === "saved" ? nativeItemKey(part.message.runtime_metadata) : undefined;
    const identity = item ? `item:${item}` : part.source === "saved" ?
      acpMessageKey(part.message) ?? `saved:${part.message.seq}` : "summary";
    const occurrence = occurrences.get(identity) ?? 0;
    occurrences.set(identity, occurrence + 1);
    return { ...part, start, separator, id: JSON.stringify([identity, occurrence]) };
  });
  return { text: positioned.map((part) => part.separator + part.text).join(""), parts: positioned };
}

/** Only real persisted seqs may identify a detail read, never snapshot ids. */
export function nativeDetailAnchor(messages: Message[], card: SubagentRun): number | undefined {
  const identity = card.runtime_metadata;
  const history = nativeHistory(messages);
  const work = nativeWorkKey(identity, card.native_thread_id, card.native_turn_id);
  if (!work) return;
  const key = subagentCacheKey(card);
  const status = (key && history.statuses.get(key) || []).find((message) => {
    const source = message.runtime_metadata;
    return message.seq !== undefined && !message.identity_unavailable && source &&
      (source.native && source.native.thread_id === card.native_thread_id &&
        source.native.turn_id === card.native_turn_id || source.record?.work?.card_id === card.card_id) &&
      source.request_id === identity?.request_id && source.attempt_id === identity?.attempt_id;
  });
  if (status) return status.seq;
  if (identity?.record?.work) return history.work.get(work)?.find((row) => !row.identity_unavailable && row.seq !== undefined)?.seq;
  if (!identity || !card.native_thread_id || !card.native_turn_id) return undefined;
  return history.work.get(work)?.find((message) =>
    !message.identity_unavailable && message.seq !== undefined && isNativeChild(message.runtime_metadata) &&
    message.runtime_metadata?.native?.root_thread_id === identity.native?.root_thread_id &&
    message.runtime_metadata?.native?.root_turn_id === identity.native?.root_turn_id)?.seq;
}

function observedCard(message: Message): SubagentRun | undefined {
  const identity = readRuntimeMetadata(message.runtime_metadata);
  const work = identity?.record?.work;
  if (identity && work) return { card_id: work.card_id, task_id: work.card_id, runtime_metadata: identity,
    status: "unknown", name: "", description: "", prompt: "", summary: "", steps: [] };
  const source = identity?.native;
  if (!["text", "thinking", "tool_use", "tool_result"].includes(message.type) || !isNativeChild(identity) || !source) return undefined;
  const key = nativeWorkKey(identity, source.thread_id, source.turn_id);
  if (!key) return undefined;
  return { card_id: `${OBSERVED_CARD_PREFIX}${key}`,
    task_id: source.thread_id, native_thread_id: source.thread_id, native_turn_id: source.turn_id,
    parent_thread_id: source.parent_thread_id, runtime_metadata: identity,
    status: "unknown", name: "", description: "", prompt: "", summary: "", steps: [] };
}

function cardAnchor(card: SubagentRun, anchor?: Message): Message {
  const { runtime_metadata, ...details } = card;
  // A synthetic card borrows the row's position. Its body belongs to saved helper details.
  return { seq: anchor?.seq, created_at: anchor?.created_at, role: "system", type: "native_subagent",
    runtime_metadata: runtime_metadata || anchor?.runtime_metadata, tool_input: details };
}

function acpInvocationCall(row: Message): string | undefined {
  const call = row.tool_input?.tool_call_id;
  if (row.acp_subagent_invocation !== true || row.seq === undefined) return;
  const scope = readRuntimeMetadata(row.runtime_metadata);
  if (scope && !scope.native && !scope.record && typeof call === "string" &&
      call === nativeCardId(row) && call === row.tool_input?.task_id) return call;
}

export function helperParent(row: Message): string | undefined {
  const metadata = row.runtime_metadata;
  const work = metadata?.record?.work;
  if (work?.kind === "command") return undefined;
  if (work?.trigger_tool_call_id && nativeWorkKey(metadata)) {
    return parentHelperKey(metadata, work.trigger_tool_call_id);
  }
  const acp = acpInvocationCall(row);
  if (acp) return parentHelperKey(metadata, acp);
  const call = metadata?.tool_call_id;
  if (metadata?.native && call && call === row.tool_input?.tool_call_id && observedCardKey(cardIdentity(row))) {
    return parentHelperKey(metadata);
  }
}

/** A dispatch is display evidence only. Keep the real work at its own anchor,
 * including when the matching tool arrives on an older page. */
function acpDispatches(rows: Message[], observations: Map<string, Message>, calls: Map<string, Message>) {
  const children = new Map<string, Message>();
  for (const row of rows) {
    const record = row.runtime_metadata?.record;
    if (row.type !== "native_subagent" || record?.source.kind !== "acp" || !record.work ||
        record.work.kind || record.source.parent_session_id !== record.source.root_session_id) continue;
    const key = nativeWorkKey(row.runtime_metadata);
    if (key) children.set(key, row);
  }
  const owners = new Map<Message, Message | null>();
  if (children.size) for (const invocation of observations.values()) {
    const ids = invocation.tool_input?.acp_dispatch;
    const scope = invocation.runtime_metadata;
    const call = acpInvocationCall(invocation);
    if (!scope || !call || !Array.isArray(ids) || ids.length > 32) continue;
    const tool = calls.get(parentHelperKey(scope, call)!);
    if (tool && !isInvocationParent(tool, invocation)) continue;
    for (const id of new Set(ids)) {
      if (typeof id !== "string") continue;
      const child = children.get(JSON.stringify(["work", scope.request_id, scope.attempt_id, id]));
      const source = child?.runtime_metadata?.record?.source;
      if (!child || source?.kind !== "acp" || source.root_session_id !== invocation.tool_input?.acp_root) continue;
      const witness = observations.get(nativeCardKey(child)!);
      if (witness?.tool_input?.acp_dispatch_call !== call) continue;
      owners.set(child, owners.has(child) ? null : invocation);
    }
  }
  return owners;
}

function isInvocationParent(tool: Message, row: Message) {
  const source = tool.runtime_metadata?.record?.source;
  return tool.type === "tool_use" && source?.kind === "acp" && source.session_id === source.root_session_id &&
    (row.tool_input?.acp_root === undefined || source.root_session_id === row.tool_input.acp_root) &&
    (tool.tool_name === "invoke_subagent" || tool.tool_name === "run_subagent") &&
    versionedToolOrigin(tool.runtime_metadata) && tool.seq !== undefined && tool.seq < row.seq!;
}

/** Associate visible parent evidence while keeping native work in its own row. */
function attachHelperCards(rows: Message[], snapshots: SubagentRun[], observations: Map<string, Message>): Message[] {
  if (!snapshots.length && !rows.some((row) => row.type === "native_subagent")) return rows;
  const calls = new Map<string, Message>();
  for (const row of rows) {
    if (row.type !== "tool_use" && row.type !== "tool_result" || row.runtime_metadata?.record &&
        !row.tool_records?.some(isVersionedToolOpening)) continue;
    const parent = parentHelperKey(row.runtime_metadata);
    if (parent && (!calls.has(parent) || row.type === "tool_use" && calls.get(parent)?.type === "tool_result")) {
      calls.set(parent, row);
    }
  }
  const dispatches = acpDispatches(rows, observations, calls);
  if (!calls.size && !dispatches.size) return rows;
  const dispatched = new Set(dispatches.values());
  const audits = new Map<Message, Message>();
  const attached = new Map<Message, Map<string, Message>>();
  const represented = new Map<string, Message>();
  const hidden = new Set<Message>();
  const nativeParents = new Map<Message, Message>();
  const snapshotRows: Message[] = [];
  const attach = (tool: Message, row: Message, key: string) => {
    let cards = attached.get(tool);
    if (!cards) attached.set(tool, cards = new Map());
    cards.set(key, row);
  };
  const visibleParent = (row: Message) => {
    const parent = helperParent(row);
    const tool = parent && calls.get(parent);
    if (!tool) return;
    const native = row.runtime_metadata?.native;
    const toolNative = tool.runtime_metadata?.native;
    if (native && (native.root_thread_id !== toolNative?.root_thread_id ||
        native.root_turn_id !== toolNative.root_turn_id)) return;
    if (native && row.tool_input?.parent_thread_id && row.tool_input.parent_thread_id !== toolNative?.thread_id) return;
    if (acpInvocationCall(row) && !isInvocationParent(tool, row)) return;
    return tool;
  };
  for (const row of rows) {
    if (row.type !== "native_subagent") continue;
    const key = nativeCardKey(row);
    if (!key) continue;
    represented.set(key, row);
    const latest = observations.get(key);
    if (latest && acpInvocationCall(latest)) {
      const parent = visibleParent(latest);
      if (parent) audits.set(parent, latest);
      if (dispatched.has(latest)) hidden.add(row);
      else if (parent) nativeParents.set(row, parent);
      continue;
    }
    const invocation = dispatches.get(row);
    if (invocation) {
      const parent = visibleParent(invocation);
      if (parent) nativeParents.set(row, parent);
      continue;
    }
    const tool = visibleParent(latest?.runtime_metadata?.native && nativeCardId(latest) === nativeCardId(row) ? latest : row);
    if (!tool) continue;
    if (row.runtime_metadata?.native) {
      nativeParents.set(row, tool);
    } else {
      attach(tool, row, key);
      hidden.add(row);
    }
  }
  for (const run of calls.size ? snapshots : []) {
    const work = run.runtime_metadata?.record?.work;
    if (work) continue;
    const parent = run.tool_call_id && parentHelperKey(run.runtime_metadata, run.tool_call_id);
    const key = subagentCacheKey(run);
    if (!parent || !key) continue;
    const row = represented.get(key);
    const card = cardAnchor(run);
    if (run.runtime_metadata?.native) {
      const tool = visibleParent(card);
      if (!tool) continue;
      if (!row) snapshotRows.push({ ...card, helper_parent: tool });
      else if (!nativeParents.has(row) && nativeCardId(row) === run.card_id &&
          (!row.helper_work || row.helper_work === nativeWorkKey(run.runtime_metadata, run.native_thread_id, run.native_turn_id))) {
        nativeParents.set(row, tool);
      }
    } else if (!row) {
      const tool = calls.get(parent);
      if (tool?.runtime_metadata?.record?.source.kind === "acp" && run.card_id === run.tool_call_id &&
          run.task_id === run.card_id) {
        snapshotRows.push({ ...card, helper_parent: tool });
      } else if (tool) attach(tool, card, key);
    }
  }
  if (!attached.size && !nativeParents.size && !snapshotRows.length && !dispatches.size) return rows;
  return rows.flatMap((row) => {
    if (hidden.has(row)) return [];
    const invocation = dispatches.get(row) ?? audits.get(row);
    if (invocation) return [{ ...row, helper_invocation: invocation, helper_parent: nativeParents.get(row) }];
    const parent = nativeParents.get(row);
    if (parent) return [{ ...row, helper_parent: parent }];
    const cards = attached.get(row);
    return [cards ? { ...row, helper_cards: Array.from(cards.values()) } : row];
  }).concat(snapshotRows);
}

export function acpSessionPatch(message: Pick<Message, "tool_input">): Record<string, unknown> | undefined {
  const value = message.tool_input?.acp_session_message;
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : undefined;
}

/** Match the original observation, not the merged participants or first visible row. */
export function acpMessagePartKey(row: MessageInput): string | undefined {
  const metadata = readRuntimeMetadata(row.runtime_metadata);
  const record = metadata?.record;
  const source = record?.source;
  const work = record?.work;
  const patch = acpSessionPatch(row);
  if (row.role !== "system" || row.type !== "text" || !metadata || record?.version !== 1 ||
      source?.kind !== "acp" || !source.session_id || !source.root_session_id ||
      !patch || typeof patch.message_id !== "string" || !patch.message_id ||
      (patch.mode !== "append" && patch.mode !== "patch")) return;
  return JSON.stringify([row.seq, metadata.request_id, metadata.attempt_id, source.root_session_id, source.session_id,
    source.parent_session_id, source.input_group_id, source.connection_generation, source.child_work_segment,
    work?.card_id, work?.parent_card_id, work?.trigger_tool_call_id, work?.kind,
    patch.message_id, patch.mode, patch.replace_content]);
}

/** The first row anchors the view. Only the current replacement and its appends supply bodies. */
export function foldAcpMessage(anchor: Message, parts: Message[]): Message {
  const blocks = parts.flatMap((part) => {
    const value = acpSessionPatch(part)?.blocks;
    return Array.isArray(value) ? value : [];
  });
  const patch = { ...acpSessionPatch(anchor) };
  if (blocks.length || "blocks" in patch) patch.blocks = blocks;
  return { ...anchor, acpMessageParts: parts, content: parts.map((part) => part.content).join(""),
    body_state: parts.some((part) => part.body_state === "preview") ? "preview" : "inline", detail_ref: undefined,
    tool_input: { ...anchor.tool_input, acp_session_message: patch } };
}

function acpMessageKey(message: Message) {
  const metadata = message.runtime_metadata;
  const source = metadata?.record?.source;
  const patch = acpSessionPatch(message);
  if (message.role !== "system" || message.type !== "text" || !metadata || source?.kind !== "acp" ||
    !patch || typeof patch.message_id !== "string" || patch.mode !== "patch" && patch.mode !== "append") return;
  return JSON.stringify([metadata.request_id, metadata.attempt_id, source.root_session_id, source.session_id,
    source.input_group_id, metadata.record?.work?.card_id, patch.message_id]);
}

export function projectAcpSessionMessages(messages: Message[]): Message[] {
  const rows: Message[] = [];
  const groups = new Map<string, { index: number; parts: Message[] }>();
  for (const message of messages) {
    const key = acpMessageKey(message);
    const patch = acpSessionPatch(message);
    if (!key || !patch) {
      rows.push(message);
      continue;
    }
    const group = groups.get(key);
    if (!group) {
      groups.set(key, { index: rows.length, parts: [message] });
      rows.push(message);
      continue;
    }
    if (patch.replace_content === true) group.parts = [message];
    else if (patch.mode === "append") group.parts.push(message);
    const current = rows[group.index];
    rows[group.index] = { ...current, tool_input: { ...current.tool_input,
      acp_session_message: { ...acpSessionPatch(current), ...patch } } };
  }
  for (const { index, parts } of groups.values()) rows[index] = foldAcpMessage(rows[index], parts);
  return projectAcpCompactions(rows);
}

/** Display filtering never changes the transcript or its global sequence. */
export function nativeChatMessages(messages: Message[], snapshots: SubagentRun[] = [], activeRequest?: string | null): Message[] {
  const cards = new Set<string>();
  const known = new Map<string, Message>();
  const cardWork = new Map<string, string>();
  for (const row of messages) {
    if (row.type !== "native_subagent") continue;
    const key = nativeCardKey(row);
    if (!key) continue;
    known.set(key, row);
    const subject = cardIdentity(row);
    const work = nativeWorkKey(subject.runtime_metadata, subject.native_thread_id, subject.native_turn_id);
    if (work) cardWork.set(key, work);
  }
  const visibleWork = new Set(cardWork.values());
  const snapshotsByWork = new Map<string | undefined, SubagentRun>();
  for (const run of snapshots) {
    if (!run.card_id) continue;
    const work = nativeWorkKey(run.runtime_metadata, run.native_thread_id, run.native_turn_id);
    if (work && !snapshotsByWork.has(work)) snapshotsByWork.set(work, run);
  }
  const visible: Message[] = [];
  for (const message of projectAcpSessionMessages(projectToolRows(messages))) {
    // Snoozing updates the pending question. Its event stays in the history
    // for transcript continuity.
    if (message.type === "question_snoozed") continue;
    if (message.type === "tool_progress" || message.type === "tool_patch" && message.runtime_metadata?.record) continue;
    if (message.type === "native_subagent") {
      const key = nativeCardId(message);
      const identity = nativeCardKey(message);
      if (!key || !identity || cards.has(identity)) continue;
      cards.add(identity);
      const work = cardWork.get(identity);
      const latest = known.get(identity);
      visible.push(latest && latest !== message && acpInvocationCall(latest) ? {
        ...message, helper_invocation: latest,
      } : work || key !== message.tool_input?.card_id ? {
        ...message, helper_work: work, tool_input: { ...message.tool_input, card_id: key },
      } : message);
    } else if (isNativeChild(message.runtime_metadata)) {
      const source = message.runtime_metadata?.native;
      const snapshot = snapshotsByWork.size
        ? snapshotsByWork.get(nativeWorkKey(message.runtime_metadata, source?.thread_id, source?.turn_id)) : undefined;
      const card = snapshot || observedCard(message);
      if (!card?.card_id) continue;
      const owner = nativeWorkKey(message.runtime_metadata, card.native_thread_id, card.native_turn_id);
      const key = subagentCacheKey(card);
      if (!key || known.has(key) || cards.has(key) || owner && visibleWork.has(owner)) continue;
      // A window may start after the status observation. Keep the real body
      // reachable without inventing completion or changing persisted rows.
      cards.add(key);
      if (owner) visibleWork.add(owner);
      visible.push(cardAnchor(card, message));
    } else if (message.type !== "thinking" || message.tool_input?.provider === "antigravity-cli") {
      visible.push(message);
    }
  }
  for (const run of snapshots) {
    const key = subagentCacheKey(run);
    const work = nativeWorkKey(run.runtime_metadata, run.native_thread_id, run.native_turn_id);
    if (key && run.card_id && (run.native_thread_id || run.runtime_metadata?.record?.work) && !cards.has(key) &&
        (!work || !visibleWork.has(work)) &&
        (["running", "unknown"].includes(run.status) || activeRequest && run.runtime_metadata?.request_id === activeRequest)) {
      cards.add(key);
      if (work) visibleWork.add(work);
      visible.push(cardAnchor(run));
    }
  }
  return attachHelperCards(visible, snapshots, known);
}

function boundHelperRows(rows: Message[]) {
  const workRows = new Map<string, Message | undefined>();
  for (const row of rows) {
    if (row.type !== "native_subagent" || !row.runtime_metadata?.native) continue;
    const card = cardIdentity(row);
    const work = row.helper_work ?? nativeWorkKey(card.runtime_metadata, card.native_thread_id, card.native_turn_id);
    if (work) workRows.set(work, workRows.has(work) ? undefined : row);
  }
  return workRows;
}

/** Both successful and failed old exec results can lack their action name. */
export function unnamedReceipt(row: Message): boolean {
  return row.type === "tool_result" && row.seq !== undefined && !row.tool_name &&
    !row.runtime_metadata?.native && !row.runtime_metadata?.record && !row.identity_unavailable &&
    !!parentHelperKey(row.runtime_metadata);
}

/** Keep mounted work across history prepends in the same view. */
export function retainNativeHelperMounts(rows: Message[], previous: Message[]): Message[] {
  const prior = boundHelperRows(previous);
  if (!prior.size) return rows;
  const replacements = new Map<Message, Message>();
  const logicalKeys = new Set(rows.filter((row) => row.type === "native_subagent").map(nativeCardKey));
  for (const [work, row] of boundHelperRows(rows)) {
    const oldRow = prior.get(work);
    if (!row || !oldRow) continue;
    const mount = nativeCardMountKey(oldRow);
    if (mount && !logicalKeys.has(mount)) replacements.set(row, { ...row, helper_mount_key: mount });
  }
  if (!replacements.size) return rows;
  return rows.map(row => replacements.get(row) ?? row);
}

/** An ordered, bound child terminal can supersede an earlier wait observation. */
export function boundChildTerminal(run: Partial<SubagentRun>): boolean {
  return Boolean(run.runtime_metadata?.native && nativeWorkKey(run.runtime_metadata, run.native_thread_id, run.native_turn_id)
    && run.status && ["completed", "failed", "interrupted"].includes(run.status));
}

/** Advance an open detail only with a later status row for that exact App Server work. */
export function nativeTerminalAfter(messages: Message[], child: SubagentRun, afterSeq: number, cached?: SubagentRun) {
  const work = nativeWorkKey(child.runtime_metadata, child.native_thread_id, child.native_turn_id);
  if (!work || !child.runtime_metadata?.native) return;
  let latest = child.status_seq ?? afterSeq;
  let terminal: Partial<SubagentRun> | undefined;
  if (cached && cached.card_id === child.card_id && cached.status_seq != null && cached.status_seq > latest &&
      nativeWorkKey(cached.runtime_metadata, cached.native_thread_id, cached.native_turn_id) === work && boundChildTerminal(cached)) {
    latest = cached.status_seq;
    terminal = cached;
  }
  const rows = nativeHistory(messages).work.get(work) ?? [];
  for (let index = rows.length - 1; index >= 0; index--) {
    const row = rows[index];
    if (row.type !== "native_subagent" || row.seq === undefined || row.seq <= latest ||
        child.card_id && nativeCardId(row) !== child.card_id) continue;
    const patch = { ...row.tool_input, runtime_metadata: row.runtime_metadata } as Partial<SubagentRun>;
    if (boundChildTerminal(patch)) return patch;
  }
  return terminal;
}

/** Rebuild a card from collected rows; no separate persistent body or ledger. */
export function nativeCardState(messages: Message[], cardId: string, cached?: SubagentRun,
  owner?: string, boundWork?: string): SubagentRun | undefined {
  const history = nativeHistory(messages);
  const cacheKey = cached && subagentCacheKey(cached);
  const key = statusKey(history, cardId, owner, cacheKey);
  let card: SubagentRun | undefined;
  let identity: RuntimeMetadata | undefined;
  let acpInvocation: { identity: RuntimeMetadata; call: string } | undefined;
  for (const message of key ? history.statuses.get(key) ?? [] : []) {
    const runtime = message.runtime_metadata?.record;
    const patch = { ...(message.tool_input as Partial<SubagentRun> ?? {}),
      ...(runtime?.work && { card_id: runtime.work.card_id }) };
    const rowIdentity = readRuntimeMetadata(message.runtime_metadata);
    // App Server deliberately omits the prompt from saved status rows.
    // Only a live observation or its verified spawn can supply the task.
    if (rowIdentity?.native) delete patch.prompt;
    const call = acpInvocationCall(message);
    acpInvocation = call && rowIdentity ? { identity: rowIdentity, call } : undefined;
    identity = rowIdentity ?? identity;
    const confirmed = card && ["completed", "failed", "cancelled", "interrupted"].includes(card.status) ? card.status : undefined;
    card = { task_id: "", status: "running", name: "", description: "", prompt: "", summary: "", steps: [],
      ...card, ...Object.fromEntries(Object.entries(patch).filter(([, value]) => value !== null && value !== undefined && value !== "")) };
    if (runtime?.observation) {
      card.status = runtime.observation.status;
      card.stop_reason = runtime.observation.stop_reason ?? null;
      card = { ...card, ...runtime.observation.presentation };
    } else if (boundChildTerminal({ ...patch, runtime_metadata: rowIdentity })) {
      card.stop_reason = patch.stop_reason ?? null;
      card.status_seq = message.seq;
    } else if (confirmed) {
      card.status = confirmed;
    } else if (rowIdentity?.native) {
      card.status_seq = message.seq;
    }
  }
  if (cached && cacheKey === key && (cached.card_id === cardId ||
      key !== undefined && nativeWorkKey(cached.runtime_metadata, cached.native_thread_id, cached.native_turn_id) === key)) {
    const confirmed = card && ["completed", "failed", "cancelled", "interrupted"].includes(card.status);
    const older = card?.status_seq != null && cached.status_seq != null && card.status_seq > cached.status_seq;
    if (card && cached.runtime_metadata?.native &&
        (older || (confirmed && (!boundChildTerminal(cached) || cached.status_seq == null)))) {
      // Keep the saved identity, status, reason and sequence together. A
      // snapshot can refresh presentation independently of terminal proof.
      const [display, fallback] = older ? [card, cached] : [cached, card];
      card = { ...cached, ...card, name: display.name || fallback.name,
        agent_path: display.agent_path || fallback.agent_path,
        description: display.description || fallback.description, steps: display.steps?.length ? display.steps : fallback.steps,
        prompt: card.prompt || cached.prompt, summary: card.summary || cached.summary };
    } else {
      const status = card?.status;
      card = { ...card, ...cached };
      if (status && confirmed && !cached.runtime_metadata?.native && cached.status !== "completed" &&
          !cached.runtime_metadata?.record?.observation) card.status = status;
      identity = readRuntimeMetadata(cached.runtime_metadata) || identity;
    }
  }
  if (!card && owner) {
    const row = history.work.get(owner)?.find((message) => message.runtime_metadata?.record?.work?.card_id === cardId);
    if (row) return observedCard(row);
  }
  const observedWork = cardId.startsWith(OBSERVED_CARD_PREFIX) ? cardId.slice(OBSERVED_CARD_PREFIX.length) : boundWork;
  if (!card && observedWork) {
    for (const message of history.work.get(observedWork) ?? []) {
      card = observedCard(message);
      if (card) {
        identity = card.runtime_metadata ?? undefined;
        break;
      }
    }
  }
  if (!card) return undefined;
  const provedInvocation = acpInvocation && acpInvocation.call === card.tool_call_id &&
    sameAttempt(acpInvocation.identity, identity);
  return { ...card, runtime_metadata: identity, acp_subagent_invocation: provedInvocation ? true : undefined };
}
