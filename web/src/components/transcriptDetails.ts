import { createContext } from "react";
import type { DisplayPage } from "../lib/nativeDetailRows";
import type { MessageInput } from "../lib/turnOutcome";
import { nativeWorkRows } from "../lib/nativeOutput";
import { ordinaryEngine } from "../lib/ordinarySteps";
import { chatProjectionIndex } from "./chatOutputVisibility";
import { toolReadKey } from "../lib/toolIdentity";
import { toolPatchFields } from "../lib/toolPatch";
import type { Message } from "../stores/sessionStore";

export const detailBudget = { entries: 32, bytes: 2 * 1024 * 1024 };

export function toolFields(row: Message) {
  return toolPatchFields.filter(field => row.tool_patch_omitted?.includes(field) ||
    Object.hasOwn(row.tool_patch ?? {}, field));
}

export function toolDetailKey(row: Message) {
  if (row.seq === undefined || row.identity_unavailable || row.body_state !== "preview" || !row.detail_ref) return;
  const key = toolReadKey(row);
  if (key) return JSON.stringify([key, row.detail_ref, toolFields(row), row.tool_preview_omitted]);
}

export const SavedHistoryContext = createContext<((body: MessageInput) => void) | undefined>(undefined);
type Entry = { kind: "tool"; body: Message } | {
  kind: "history"; page: DisplayPage; latestNativeSeq: number; lastSavedSeq: number;
  refresh: number; connection: number; connected: boolean;
};

/** One opening owns the verified data. Eviction leaves only the read intent,
 * so virtual remounts cannot turn a long scroll into a burst of requests. */
export class TranscriptDetails {
  // Only a reader still on the log may replay its range. The old page and
  // its navigation authority expire independently on disconnect.
  readonly viewing = new Map<string, { top: number; anchor?: number; through?: number }>();
  // Also watch closed, evicted and still loading readers, without keeping their rows alive.
  private references = new Map<string, { member: string; seq: number; history: boolean }>();
  private entries = new Map<string, { value: Entry; bytes: number }>();
  private evicted = new Set<string>();
  private bytes = 0;

  watchStep(member: string, message: Message) {
    for (const row of message.tool_records ?? [message, message.tool_output_message]) {
      if (row?.seq === undefined) continue;
      const key = toolDetailKey(row) ?? toolReadKey(row);
      if (key) this.references.set(key, { member, seq: row.seq, history: false });
    }
  }

  watchHistory(member: string, work: string, seq: number) {
    if (!this.references.has(work)) this.references.set(work, { member, seq: this.viewing.get(work)?.anchor ?? seq, history: true });
  }

  bindHistory(work: string, anchor: number, page: DisplayPage | null) {
    const intent = this.viewing.get(work);
    if (!intent) return;
    const reference = this.references.get(work);
    if (reference) reference.seq = anchor;
    if (anchor !== intent.anchor) intent.through = undefined;
    intent.anchor = anchor;
    if (page) intent.through = page.messages.at(-1)?.seq ?? undefined;
  }

  reconcile(messages: Message[], projected: Message[]) {
    const retired = new Set<string>();
    let historyChanged = false;
    const { tools, helpers } = chatProjectionIndex(projected);
    for (const [key, { member, seq, history }] of this.references) {
      if (history) {
        if (helpers.has(key) && nativeWorkRows(messages, key).some(row => row.seq === seq && !row.identity_unavailable)) continue;
        this.viewing.delete(key);
        historyChanged = true;
      } else {
        const entry = tools.get(seq);
        if (entry && ordinaryEngine(entry.row) && (toolDetailKey(entry.record) ?? toolReadKey(entry.record)) === key) continue;
      }
      this.references.delete(key);
      this.forget(key);
      if (!history || !helpers.has(key)) retired.add(member);
    }
    return { retired, historyChanged };
  }

  get hasReferences() {
    return this.references.size > 0;
  }

  peek(key: string) {
    return this.entries.get(key)?.value;
  }

  needsReload(key: string) {
    return this.evicted.has(key);
  }

  disconnect() {
    for (const [key, entry] of this.entries) {
      if (entry.value.kind === "history") this.forget(key);
    }
  }

  touch(key: string) {
    const entry = this.entries.get(key);
    if (!entry) return;
    this.entries.delete(key);
    this.entries.set(key, entry);
  }

  forget(key: string) {
    this.bytes -= this.entries.get(key)?.bytes ?? 0;
    this.entries.delete(key);
    this.evicted.delete(key);
  }

  remember(key: string, value: Entry) {
    this.forget(key);
    const bytes = new TextEncoder().encode(JSON.stringify(value)).byteLength;
    if (bytes > detailBudget.bytes) {
      this.evicted.add(key);
      return;
    }
    this.entries.set(key, { value, bytes });
    this.bytes += bytes;
    while (this.entries.size > detailBudget.entries || this.bytes > detailBudget.bytes) {
      const oldest = this.entries.keys().next().value!;
      this.forget(oldest);
      this.evicted.add(oldest);
    }
  }
}
