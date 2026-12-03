import type { RuntimeMetadata } from "../api";
import type { Message, StreamingItem, SubagentRun } from "../stores/sessionStore";
import { projectAcpCompactions } from "./acpCompaction";
import { readRuntimeMetadata, sameAttempt } from "./toolIdentity";
import { projectVersionedToolRows } from "./versionedTool";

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

function workKey(identity: RuntimeMetadata, thread: string | null | undefined, turn: string | null | undefined): string {
  const card = identity.record?.work?.card_id;
  if (card) return JSON.stringify([identity.request_id, identity.attempt_id, card]);
  // Missing fields can still match older collected rows. Keep them distinct
  // from an explicit null in a status patch or snapshot.
  return JSON.stringify([identity.request_id, identity.attempt_id,
    thread === undefined ? false : thread, turn === undefined ? false : turn]);
}

export function nativeWorkKey(value: unknown, thread?: unknown, turn?: unknown): string | undefined {
  const identity = readRuntimeMetadata(value);
  if (!identity) return;
  if (identity.record?.work?.card_id) return workKey(identity, undefined, undefined);
  if (typeof thread === "string" && thread && typeof turn === "string" && turn) return workKey(identity, thread, turn);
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
  statuses: Map<unknown, Message[]>;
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
  const history: NativeHistory = { statuses: new Map(), work: new Map(), answers: new Map() };
  for (const message of messages) {
    const identity = message.runtime_metadata;
    if (message.type === "native_subagent") {
      groupRow(history.statuses, identity?.record?.work?.card_id ?? message.tool_input?.card_id, message);
    }
    if (identity && (isNativeChild(identity) || (message.type === "text" && message.role === "assistant"))) {
      const key = workKey(identity, identity.native?.thread_id, identity.native?.turn_id);
      groupRow(history.work, key, message);
      if (message.type === "text" && message.role === "assistant") groupRow(history.answers, key, message);
    }
  }
  nativeHistories.set(messages, history);
  return history;
}

function nativeAnswerRows(messages: Message[], run: SubagentRun): Message[] | undefined {
  const identity = run.runtime_metadata;
  return identity ? nativeHistory(messages).answers.get(workKey(identity, run.native_thread_id, run.native_turn_id)) : undefined;
}

type NativeAnswerPart = { text: string } & (
  { source: "saved"; message: Message } | { source: "preview"; key: string } | { source: "summary" }
);

const NATIVE_ANSWER_SEPARATOR = "\n\n";

export function nativeAnswer(run: SubagentRun, workPreviews: StreamingItems | undefined, messages?: Message[]) {
  const collected = messages && nativeAnswerRows(messages, run);
  const parts: NativeAnswerPart[] = collected && (collected.length > 1 || collected[0]?.content)
    ? collected.map((message) => ({ source: "saved", message, text: message.content ?? "" }))
    : run.summary ? [{ source: "summary", text: run.summary }] : [];
  for (const [key, item] of Object.entries(workPreviews ?? EMPTY_STREAMING_ITEMS)) {
    if (item.content && item.kind !== "thinking") parts.push({ source: "preview", key, text: item.content });
  }
  let offset = 0;
  const occurrences = new Map<string, number>();
  const positioned = parts.map((part, index) => {
    const separator = index ? NATIVE_ANSWER_SEPARATOR : "";
    offset += separator.length;
    const start = offset;
    offset += part.text.length;
    const item = part.source === "preview" ? part.key : part.source === "saved" ? nativeItemKey(part.message.runtime_metadata) : undefined;
    const identity = item ? `item:${item}` : part.source === "saved" ? `saved:${part.message.seq}` : "summary";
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
  const status = history.statuses.get(card.card_id)?.find((message) => {
    const source = message.runtime_metadata;
    return message.seq !== undefined && source &&
      (source.native || source.record?.work?.card_id === card.card_id) &&
      source.request_id === identity?.request_id && source.attempt_id === identity?.attempt_id;
  });
  if (status) return status.seq;
  if (identity?.record?.work) return history.work.get(workKey(identity, undefined, undefined))?.find((row) => row.seq !== undefined)?.seq;
  if (!identity || !card.native_thread_id || !card.native_turn_id) return undefined;
  return history.work.get(workKey(identity, card.native_thread_id, card.native_turn_id))?.find((message) =>
    message.seq !== undefined && isNativeChild(message.runtime_metadata) &&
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
  return { card_id: `${OBSERVED_CARD_PREFIX}${workKey(identity, source.thread_id, source.turn_id)}`,
    task_id: source.thread_id, native_thread_id: source.thread_id, native_turn_id: source.turn_id,
    parent_thread_id: source.parent_thread_id, runtime_metadata: identity,
    status: "unknown", name: "", description: "", prompt: "", summary: "", steps: [] };
}

function cardAnchor(card: SubagentRun, anchor?: Message): Message {
  const { runtime_metadata, ...details } = card;
  return { ...anchor, role: "system", type: "native_subagent", content: undefined,
    runtime_metadata: runtime_metadata || anchor?.runtime_metadata, tool_input: details };
}

export function acpSessionPatch(message: Message): Record<string, unknown> | undefined {
  const value = message.tool_input?.acp_session_message;
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : undefined;
}

/** Apply original ACP message patches without moving the first displayed row. */
export function projectAcpSessionMessages(messages: Message[]): Message[] {
  const rows: Message[] = [];
  const indices = new Map<string, number>();
  for (const message of messages) {
    const metadata = message.runtime_metadata;
    const source = metadata?.record?.source;
    const patch = acpSessionPatch(message);
    if (message.role !== "system" || message.type !== "text" || !metadata || source?.kind !== "acp" ||
        !patch || typeof patch.message_id !== "string" || patch.mode !== "patch" && patch.mode !== "append") {
      rows.push(message);
      continue;
    }
    const key = JSON.stringify([metadata.request_id, metadata.attempt_id, source.root_session_id, source.session_id,
      source.input_group_id, metadata.record?.work?.card_id, patch.message_id]);
    const index = indices.get(key);
    if (index === undefined) {
      indices.set(key, rows.length);
      rows.push(message);
      continue;
    }
    const current = rows[index];
    const previous = acpSessionPatch(current);
    const content = typeof message.content === "string" ? message.content : "";
    const combined = { ...previous, ...patch };
    if (patch.replace_content === true) {
      combined.blocks = Array.isArray(patch.blocks) ? patch.blocks : [];
    } else if (patch.mode === "append" && Array.isArray(patch.blocks)) {
      combined.blocks = [...(Array.isArray(previous?.blocks) ? previous.blocks : []), ...patch.blocks];
    }
    rows[index] = { ...current, content: patch.replace_content === true ? content
      : patch.mode === "append" ? `${current.content ?? ""}${content}` : current.content,
    tool_input: { ...current.tool_input, acp_session_message: combined } };
  }
  return projectAcpCompactions(rows);
}

/** Display filtering never changes the transcript or its global sequence. */
export function nativeChatMessages(messages: Message[], snapshots: SubagentRun[] = [], activeRequest?: string | null): Message[] {
  const cards = new Set<string>();
  const known = new Set(messages.filter((message) => message.type === "native_subagent").map((message) =>
    nativeWorkKey(message.runtime_metadata, message.tool_input?.native_thread_id, message.tool_input?.native_turn_id)));
  const snapshotsByWork = new Map<string | undefined, SubagentRun>();
  for (const run of snapshots) {
    if (!run.card_id) continue;
    const work = nativeWorkKey(run.runtime_metadata, run.native_thread_id, run.native_turn_id);
    if (!snapshotsByWork.has(work)) snapshotsByWork.set(work, run);
  }
  const visible: Message[] = [];
  for (const message of projectAcpSessionMessages(projectVersionedToolRows(messages))) {
    // Snoozing updates the pending question. Its event stays in the history
    // for transcript continuity.
    if (message.type === "question_snoozed") continue;
    if (message.type === "tool_progress" || message.type === "tool_patch" && message.runtime_metadata?.record) continue;
    if (message.type === "native_subagent") {
      const key = message.runtime_metadata?.record?.work?.card_id ?? message.tool_input?.card_id;
      const identity = nativeWorkKey(message.runtime_metadata) ?? key;
      if (typeof key !== "string" || typeof identity !== "string" || cards.has(identity)) continue;
      cards.add(identity);
      visible.push(key === message.tool_input?.card_id ? message : {
        ...message, tool_input: { ...message.tool_input, card_id: key },
      });
    } else if (isNativeChild(message.runtime_metadata)) {
      const source = message.runtime_metadata?.native;
      const snapshot = snapshotsByWork.size
        ? snapshotsByWork.get(nativeWorkKey(message.runtime_metadata, source?.thread_id, source?.turn_id)) : undefined;
      const card = snapshot || observedCard(message);
      if (!card?.card_id) continue;
      const owner = nativeWorkKey(message.runtime_metadata, card.native_thread_id, card.native_turn_id);
      const key = message.runtime_metadata?.record?.work ? owner ?? card.card_id : card.card_id;
      if (known.has(owner) || cards.has(key)) continue;
      // A window may start after the status observation. Keep the real body
      // reachable without inventing completion or changing persisted rows.
      cards.add(key);
      visible.push(cardAnchor(card, message));
    } else if (message.type !== "thinking" || message.tool_input?.provider === "antigravity-cli") {
      visible.push(message);
    }
  }
  for (const run of snapshots) {
    const key = run.runtime_metadata?.record?.work ? nativeWorkKey(run.runtime_metadata) ?? run.card_id : run.card_id;
    if (key && run.card_id && (run.native_thread_id || run.runtime_metadata?.record?.work) && !cards.has(key) &&
        (["running", "unknown"].includes(run.status) || activeRequest && run.runtime_metadata?.request_id === activeRequest)) {
      cards.add(key);
      visible.push(cardAnchor(run));
    }
  }
  return visible;
}

/** Rebuild a card from collected rows; no separate persistent body or ledger. */
export function nativeCardState(messages: Message[], cardId: string, cached?: SubagentRun,
  owner?: string): SubagentRun | undefined {
  const history = nativeHistory(messages);
  let card: SubagentRun | undefined;
  let identity: RuntimeMetadata | undefined;
  let acpInvocation: { identity: RuntimeMetadata; call: string } | undefined;
  for (const message of history.statuses.get(cardId) ?? []) {
    if (owner && nativeWorkKey(message.runtime_metadata) !== owner) continue;
    const runtime = message.runtime_metadata?.record;
    const patch = { ...(message.tool_input as Partial<SubagentRun> ?? {}),
      ...(runtime?.work && { card_id: runtime.work.card_id }) };
    const rowIdentity = readRuntimeMetadata(message.runtime_metadata);
    acpInvocation = message.acp_subagent_invocation === true && rowIdentity && typeof patch.tool_call_id === "string"
      ? { identity: rowIdentity, call: patch.tool_call_id } : undefined;
    identity = rowIdentity ?? identity;
    const confirmed = card && ["completed", "failed", "cancelled", "interrupted"].includes(card.status) ? card.status : undefined;
    card = { task_id: "", status: "running", name: "", description: "", prompt: "", summary: "", steps: [],
      ...card, ...Object.fromEntries(Object.entries(patch).filter(([, value]) => value !== null && value !== undefined && value !== "")) };
    if (runtime?.observation) {
      card.status = runtime.observation.status;
      card.stop_reason = runtime.observation.stop_reason ?? null;
      card = { ...card, ...runtime.observation.presentation };
    } else if (confirmed) {
      card.status = confirmed;
    }
  }
  if (cached?.card_id === cardId && (!owner || nativeWorkKey(cached.runtime_metadata) === owner)) {
    const confirmed = card && ["completed", "failed", "cancelled", "interrupted"].includes(card.status) ? card.status : undefined;
    card = { ...card, ...cached };
    if (confirmed && cached.status !== "completed" && !cached.runtime_metadata?.record?.observation) card.status = confirmed;
    identity = readRuntimeMetadata(cached.runtime_metadata) || identity;
  }
  if (!card && owner) {
    const row = history.work.get(owner)?.find((message) => message.runtime_metadata?.record?.work?.card_id === cardId);
    if (row) return observedCard(row);
  }
  if (!card && cardId.startsWith(OBSERVED_CARD_PREFIX)) {
    for (const message of history.work.get(cardId.slice(OBSERVED_CARD_PREFIX.length)) ?? []) {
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
