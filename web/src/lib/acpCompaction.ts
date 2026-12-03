import type { components } from "../api/contracts";
import type { Message } from "../stores/sessionStore";

export type AcpCompactionPatch = components["schemas"]["AcpCompactionStatePatch" | "AcpCompactionChunk"];
export type AcpCompactionObservation = Pick<Message, "seq" | "detail_ref" | "body_state" | "runtime_metadata">
  & { compaction: AcpCompactionPatch };
type AcpCompactionSummary = {
  status?: string;
  error?: string | null;
  blocks: Record<string, unknown>[];
  incomplete?: boolean;
};
export type AcpCompactionView = { key: string; records: AcpCompactionObservation[] };

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isContentBlock(value: unknown): value is Record<string, unknown> {
  return isRecord(value) && typeof value.type === "string" && !!value.type &&
    (value.type !== "text" || typeof value.text === "string");
}

export function isAcpCompactionPatch(value: unknown): value is AcpCompactionPatch {
  if (!isRecord(value) || typeof value.compaction_id !== "string" || !value.compaction_id ||
      typeof value.during_resume !== "boolean") return false;
  if (value.mode === "append") {
    return isContentBlock(value.block);
  }
  return value.mode === "update" && typeof value.status === "string" && !!value.status &&
    (value.summary == null || Array.isArray(value.summary) && value.summary.every(isContentBlock)) &&
    (value.summary_incomplete == null || value.summary_incomplete === true && value.summary === null) &&
    (value.error === undefined || value.error === null || typeof value.error === "string");
}

function applyPatch(summary: AcpCompactionSummary, patch: AcpCompactionPatch) {
  if (patch.mode === "append") {
    summary.blocks.push(patch.block);
    return;
  }
  summary.status = patch.status;
  if ("summary" in patch) {
    summary.blocks = [...patch.summary ?? []];
    summary.incomplete = patch.summary_incomplete === true;
  }
  if ("error" in patch) summary.error = patch.error;
}

export function foldAcpCompactions(records: AcpCompactionObservation[], saved?: ReadonlyMap<number, AcpCompactionPatch>) {
  const summary: AcpCompactionSummary = { blocks: [] };
  for (const row of records) {
    const full = row.seq == null ? undefined : saved?.get(row.seq);
    applyPatch(summary, full ?? row.compaction);
  }
  return summary;
}

/** Group the committed patches at each entity's first visible sequence. */
export function projectAcpCompactions(messages: Message[]): Message[] {
  const rows: Message[] = [];
  const views = new Map<string, AcpCompactionView>();
  for (const message of messages) {
    const source = message.runtime_metadata?.record?.source;
    const patch = message.compaction;
    if (message.role !== "system" || message.type !== "native_compaction" || source?.kind !== "acp" || !patch) {
      rows.push(message);
      continue;
    }
    const key = JSON.stringify([source.root_session_id, source.session_id, patch.compaction_id]);
    let view = views.get(key);
    if (!view) {
      view = { key, records: [] };
      views.set(key, view);
      rows.push({ ...message, compactionView: view });
    }
    view.records.push({ seq: message.seq, detail_ref: message.detail_ref, body_state: message.body_state,
      runtime_metadata: message.runtime_metadata, compaction: patch });
  }
  return rows;
}
