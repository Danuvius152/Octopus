import type { NativeDetailPage } from "../api";
import type { Message } from "../stores/sessionStore";
import { acpSessionPatch, isChildOutput, nativeWorkKey } from "./nativeOutput";
import { projectToolRows } from "./toolIdentity";
import { normalizeMessage, type MessageInput } from "./turnOutcome";
import { addSavedToolContext, consistentVersionedTools, mergeSavedToolRows, versionedToolOrigin } from "./versionedTool";

// Only the server cursor advances pagination. A shorter reconnect page
// can still have previously visible live rows past that cursor.
export type DisplayPage = NativeDetailPage & { shownThrough?: number; contexts?: Record<number, MessageInput> };

const detailTypes = new Set(["text", "thinking", "tool_use", "tool_result", "tool_patch", "native_compaction"]);

export function detailRows(page: NativeDetailPage["messages"]) {
  return page.map((row) => ({
    ...row, seq: row.seq ?? undefined, created_at: row.created_at ?? undefined,
    session_id: row.session_id ?? undefined, tool_input: row.tool_input ?? undefined, tool_name: row.tool_name ?? undefined,
    tool_use_id: row.tool_use_id ?? undefined, is_error: row.is_error ?? undefined, cost: row.cost ?? undefined,
  }));
}

export function prepareDetail(page: DisplayPage | null) {
  const savedCard = page?.child.runtime_metadata;
  const workKey = nativeWorkKey(savedCard, page?.child.native_thread_id, page?.child.native_turn_id);
  const saved = page ? detailRows(page.messages).map(row => {
    const message = normalizeMessage(row);
    const context = row.seq !== undefined && page.contexts?.[row.seq];
    return context ? addSavedToolContext(message, context) : message;
  }) : [];
  const calls = new Set(saved.filter((row) =>
    row.type === "tool_use" || row.type === "tool_result" || row.type === "tool_patch")
    .map((row) => versionedToolOrigin(row.runtime_metadata)).filter((call) => call !== undefined));
  return { page, workKey, saved, calls };
}

/** The visible log and its virtual row use the same read and observation boundaries. */
export function joinDetail({ page, workKey, saved, calls }: ReturnType<typeof prepareDetail>, live: Message[],
  identity: { latestNativeSeq: number; lastSavedSeq: number; requireNativeReference: boolean }, command = false) {
  if (!page) return [];
  const card = page.child.runtime_metadata;
  if (!card?.record?.work) {
    if (!identity.requireNativeReference || !workKey) return projectToolRows(saved);
    // History prepends cannot fill gaps in a detail page. Only append
    // later collected items of this exact turn beyond both read cursors.
    const through = Math.max(identity.latestNativeSeq, page.next_after_seq ?? -1, saved.at(-1)?.seq ?? -1);
    const appended = live.filter(row => detailTypes.has(row.type) && row.seq !== undefined && row.seq > through &&
      (!page.has_more || row.seq <= (page.shownThrough ?? -1)));
    return projectToolRows([...saved, ...appended]);
  }
  const work = nativeWorkKey(card);
  const known = live.filter((row) => detailTypes.has(row.type) && row.seq !== undefined &&
    (command ? calls.has(versionedToolOrigin(row.runtime_metadata)!) :
      nativeWorkKey(row.runtime_metadata) === work));
  const sequences = new Set(saved.map((row) => row.seq));
  // An unread saved page may contain a newer replacement of this message.
  const updates = known.filter((row) => !sequences.has(row.seq) &&
    !(page.has_more && (acpSessionPatch(row)?.mode === "append" || row.compaction?.mode === "append")) &&
    (row.seq! > identity.lastSavedSeq || row.seq! > (page.next_after_seq ?? -1) &&
      (row.type === "tool_result" || row.type === "tool_patch") && calls.has(versionedToolOrigin(row.runtime_metadata)!)));
  const merged = [...mergeSavedToolRows(known, saved).map(normalizeMessage), ...updates]
    .sort((a, b) => (a.seq ?? -1) - (b.seq ?? -1));
  return projectToolRows(consistentVersionedTools(merged) ? merged : saved);
}

export function liveDetailSeq(message: Message, page: DisplayPage | null) {
  const seq = message.acpMessageParts?.at(-1)?.seq ?? message.seq;
  return isChildOutput(message) && seq !== undefined && seq > (page?.next_after_seq ?? -1) ? seq : undefined;
}
