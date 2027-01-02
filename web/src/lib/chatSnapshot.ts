export const MAX_ATTACHMENTS_PER_MESSAGE = 10;
export const MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024;

export type DraftReceipt = {
  sessionId: string; clientId: string; text: string; fileIds: string[];
  // Legacy receipts are handoff openings. Ordinary messages can only
  // query their original ID and never acquire the close-handoff action.
  kind?: "message";
  ordinary?: true;
  readOnly?: true;
  originalDraft: boolean; editedHere?: true;
  // A damaged snapshot proves neither ownership of the composer nor its
  // contents. Keep the original identity for reconciliation across reloads.
  lookupOnly?: true;
};
export type DraftReceiptId = Pick<DraftReceipt, "sessionId" | "clientId">;
export type Recovery = { sessionId: string; clientId?: string; requiredFiles: number; opening: boolean; retryId?: string };
export type ChatSnapshot = { text: string; recovery: Recovery | null; receipts: DraftReceipt[] };
export const draftReceiptKey = ({ sessionId, clientId }: DraftReceiptId) => JSON.stringify([sessionId, clientId]);

function parse(raw: string): unknown {
  try { return JSON.parse(raw); }
  catch { return undefined; }
}

const object = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const id = (value: unknown): value is string => typeof value === "string" && Boolean(value.trim()) &&
  !/[\ud800-\udfff]/u.test(value);

function validRecovery(value: unknown): value is Recovery {
  return object(value) && id(value.sessionId) && typeof value.opening === "boolean" &&
    (value.clientId === undefined || id(value.clientId)) && (value.retryId === undefined || id(value.retryId)) &&
    typeof value.requiredFiles === "number" && Number.isSafeInteger(value.requiredFiles) && value.requiredFiles >= 0 &&
    value.requiredFiles <= MAX_ATTACHMENTS_PER_MESSAGE;
}

function validReceipt(value: unknown): value is DraftReceipt {
  return object(value) && id(value.sessionId) && id(value.clientId) && typeof value.text === "string" &&
    (value.kind === undefined || value.kind === "message" && !value.editedHere) &&
    (value.ordinary === undefined || value.ordinary === true && value.kind === "message" &&
      !value.originalDraft && !value.editedHere && !value.lookupOnly) &&
    (value.readOnly === undefined || value.readOnly === true && value.kind === "message") &&
    Array.isArray(value.fileIds) && value.fileIds.length <= MAX_ATTACHMENTS_PER_MESSAGE && value.fileIds.every(id) &&
    typeof value.originalDraft === "boolean" && (value.editedHere === undefined || value.editedHere === true && !value.originalDraft) &&
    (value.lookupOnly === undefined || value.lookupOnly === true && !value.originalDraft && !value.editedHere);
}

export const canCloseHandoff = (receipt: DraftReceipt) => receipt.kind === undefined && !receipt.lookupOnly;

function hasRetry(receipts: DraftReceipt[], recovery: Recovery | null) {
  return recovery?.retryId !== undefined && receipts.some(r =>
    r.sessionId === recovery.sessionId && r.clientId === recovery.retryId);
}

// Released clients replace the whole shared snapshot and can close every
// opening ID. They must neither own nor rewrite GET-only receipts. Keep an
// unedited message, or an edit bound to its retry, with that receipt.
export function encodeChat({ receipts, recovery, text }: ChatSnapshot) {
  const openings = receipts.filter(canCloseHandoff);
  const lookups = receipts.filter(r => !canCloseHandoff(r)).map(r =>
    r.originalDraft && r.text !== text ? { ...r, originalDraft: false } : r);
  const retry = hasRetry(lookups, recovery);
  const original = lookups.some(r => r.originalDraft);
  return {
    primary: JSON.stringify({ text: original || retry ? "" : text, openings, recovery: retry ? null : recovery }),
    isolated: lookups.length ? JSON.stringify({ lookups, text: retry && !original ? text : "", recovery: retry ? recovery : null }) : null,
  };
}

function decodeSnapshot(value: unknown, isolated: string | null): ChatSnapshot | null {
  if (!object(value) || typeof value.text !== "string" || !Array.isArray(value.openings) ||
      !value.openings.every(validReceipt) || value.openings.some(r => r.kind === "message") || "lookups" in value ||
      !(value.recovery === null || validRecovery(value.recovery))) return null;
  const { openings, recovery, text } = value;
  if (recovery?.retryId && !hasRetry(openings, recovery)) return null;
  const result: ChatSnapshot = { receipts: openings, text, recovery };
  if (isolated !== null) {
    const saved = parse(isolated);
    if (!object(saved) || !Array.isArray(saved.lookups) || !saved.lookups.every(validReceipt) ||
        saved.lookups.some(canCloseHandoff) || typeof saved.text !== "string" ||
        !(saved.recovery === null || validRecovery(saved.recovery) && hasRetry(saved.lookups, saved.recovery))) return null;
    const owners = saved.lookups.filter(r => r.originalDraft);
    if (owners.length > 1 || saved.text && (!saved.recovery || owners.length)) return null;
    // Only an older writer can supply an independent composer alongside a
    // linked lookup. Even identical characters then belong to the new edit.
    if (text || recovery || openings.some(r => r.originalDraft || r.editedHere)) {
      for (const owner of owners) owner.originalDraft = false;
    } else {
      result.text = owners[0]?.text ?? saved.text;
      result.recovery = saved.recovery;
    }
    result.receipts = [...openings, ...saved.lookups];
  }
  return new Set(result.receipts.map(draftReceiptKey)).size === result.receipts.length ? result : null;
}

export function decodeChat(raw: string, isolated: string | null): ChatSnapshot | null {
  return decodeSnapshot(parse(raw), isolated);
}

export function decodeLegacy(text: string, raw: string | null, isolated: string | null) {
  return decodeSnapshot({ text, recovery: null, openings: raw === null ? [] : parse(raw) }, isolated);
}

function receiptFragments(value: unknown) {
  if (Array.isArray(value)) return value.filter(object);
  if (object(value)) return [value, ...Object.values(value).filter(object)];
  return [];
}

function retiredLegacyOpenings(snapshot: unknown) {
  const ids = object(snapshot) && snapshot.retiredLegacyOpenings;
  return new Set<string>(Array.isArray(ids) ? ids.filter(id => typeof id === "string") : []);
}

export function salvageChat(raw: string | null, legacy: string | null, plain: string | null, isolated: string | null) {
  const snapshot = raw === null ? null : parse(raw);
  const saved = isolated === null ? null : parse(isolated);
  const fragments = new Set<string>();
  function preview(text: unknown) {
    if (typeof text === "string" && text) fragments.add(text);
  }
  preview(plain);
  const receipts = new Map<string, DraftReceipt>();
  let staleLegacy = false;
  function collect(value: unknown, retired?: Set<string>) {
    if (!object(value)) return;
    preview(value.text);
    if (!id(value.sessionId) || !id(value.clientId)) return;
    const identity = { sessionId: value.sessionId, clientId: value.clientId };
    const key = draftReceiptKey(identity);
    if (retired?.has(key)) {
      staleLegacy = true;
      return;
    }
    if (!validReceipt(value) && receipts.has(key)) return;
    // Salvaged identities stay lookup-only even after discard and reload.
    receipts.set(key, { ...identity, text: typeof value.text === "string" ? value.text : "",
      fileIds: validReceipt(value) ? value.fileIds : [], originalDraft: false, lookupOnly: true });
  }
  const retired = retiredLegacyOpenings(snapshot);
  for (const key of retiredLegacyOpenings(saved)) retired.add(key);
  if (legacy !== null) {
    const entries = parse(legacy);
    if (Array.isArray(entries) || object(entries)) {
      for (const receipt of receiptFragments(entries)) collect(receipt, retired);
    } else preview(legacy);
  }
  let recovery: Recovery | null = null;
  for (const [value, original] of [[snapshot, raw], [saved, isolated]]) {
    if (object(value)) {
      preview(value.text);
      if (Array.isArray(value.fragments)) value.fragments.forEach(preview);
      const source = value.lookupRecovery ?? value.recovery;
      if (object(source)) collect({ sessionId: source.sessionId, clientId: source.retryId });
      if (validRecovery(source)) recovery ??= source;
      for (const receipt of receiptFragments(value.openings)) collect(receipt);
      for (const receipt of receiptFragments(value.lookups)) collect(receipt);
    } else if (Array.isArray(value)) value.forEach(row => collect(row));
    else preview(original);
  }
  return { fragments: [...fragments], receipts: [...receipts.values()], recovery, staleLegacy, retired };
}

// Never write a damaged opening array back for clients that can close its
// entries. Save only copyable fragments and GET identities. Without text
// this remains a damaged record until the user explicitly discards it.
export function retireDamagedSession(damage: ReturnType<typeof salvageChat> & { legacy: string | null }, sessionId: string) {
  const lookups = damage.receipts.filter(r => r.sessionId !== sessionId);
  const recovery = damage.recovery?.sessionId === sessionId ? null : damage.recovery;
  if (lookups.length === damage.receipts.length && recovery === damage.recovery) return null;
  const retired = new Set(damage.retired);
  if (damage.legacy !== null) {
    for (const entry of receiptFragments(parse(damage.legacy))) {
      if (entry.sessionId === sessionId && id(entry.clientId)) retired.add(draftReceiptKey({ sessionId, clientId: entry.clientId }));
    }
  }
  return JSON.stringify({ fragments: damage.fragments, lookups, recovery, retiredLegacyOpenings: [...retired] });
}
