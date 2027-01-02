import { createStore } from "zustand/vanilla";
import { useSessionStore } from "../stores/sessionStore";
import type { classifySubmission } from "./submission";
import { decodeChat, decodeLegacy, draftReceiptKey, encodeChat, retireDamagedSession, salvageChat, type ChatSnapshot,
  type DraftReceiptId, type DraftReceipt, type Recovery } from "./chatSnapshot";
export type { DraftReceipt } from "./chatSnapshot";

type Kind = "application" | "chat";
type KnownOutcome = Exclude<ReturnType<typeof classifySubmission>, "unknown">;
const records = new Map<string, TextDraft>();
const prefix = "octopus.text-draft.v1:";
const saveFailure = "Text draft could not be saved in this tab. Keep a copy before refreshing.";
const readFailure = "Saved draft could not be read in this tab. Keep a copy of your edits.";
const cleanupFailure = "Older draft data could not be removed from this tab. Keep a copy before refreshing.";
let cleanupError: string | null = null;
const user = () => {
  const state = useSessionStore.getState();
  return state.token ? state.identity?.user_id : null;
};
const storageKey = (owner: string, key: string) => prefix + JSON.stringify([owner, ...JSON.parse(key)]);
const chatKey = JSON.stringify(["chat", "shared"]);
const snapshotKey = (owner: string) => storageKey(owner, JSON.stringify(["chat-snapshot", "shared"]));
const lookupKey = (owner: string) => storageKey(owner, JSON.stringify(["chat-lookups", "shared"]));
const legacyOpenings = (owner: string) => storageKey(owner, JSON.stringify(["opening-receipts", "chat", "shared"]));

// Only canonical keys written by this namespace establish ownership. One
// invalid or unfamiliar key must not hide later entries or be swept with them.
function* draftKeys() {
  for (const key of Object.keys(sessionStorage)) {
    if (!key.startsWith(prefix)) continue;
    let parts: unknown;
    try { parts = JSON.parse(key.slice(prefix.length)); }
    catch { continue; }
    if (!Array.isArray(parts) || !parts.every(x => typeof x === "string" && x.length > 0) ||
        prefix + JSON.stringify(parts) !== key) continue;
    const [owner, kind, id] = parts as string[];
    if (key === snapshotKey(owner) || key === lookupKey(owner) || key === legacyOpenings(owner) ||
        parts.length === 3 && (kind === "application" || kind === "chat" && id === "shared")) {
      yield { key, owner, kind, id };
    }
  }
}

// The key alone must distinguish receipts and recovery from ordinary text
// before identity is known and when a stored value cannot be read.
function hasChatConstraints(owner?: string | null) {
  for (const entry of draftKeys()) {
    if ((!owner || entry.owner === owner) && (entry.kind === "chat-snapshot" ||
      entry.kind === "chat-lookups" || entry.kind === "opening-receipts")) return true;
  }
  return false;
}

function readChat(owner: string) {
  const raw = sessionStorage.getItem(snapshotKey(owner));
  const isolated = sessionStorage.getItem(lookupKey(owner));
  if (raw !== null) {
    const saved = decodeChat(raw, isolated);
    if (saved) return { saved, primary: true };
  }
  const legacy = sessionStorage.getItem(legacyOpenings(owner));
  const plain = sessionStorage.getItem(storageKey(owner, chatKey));
  const saved = raw === null ? decodeLegacy(plain ?? "", legacy, isolated) : null;
  if (saved) return { saved, primary: false };
  return { damage: { owner, raw, legacy, plain, isolated, ...salvageChat(raw, legacy, plain, isolated) } };
}

type Damage = NonNullable<ReturnType<typeof readChat>["damage"]>;

function removeDamagedSession(damage: Damage, sessionId: string): Damage {
  const { owner } = damage;
  const isolated = retireDamagedSession(damage, sessionId);
  if (!isolated) return damage;
  let { raw, legacy } = damage;
  // Isolate survivors before removing any old copy. An empty primary also
  // masks an older opening list when its cleanup is refused.
  sessionStorage.setItem(lookupKey(owner), isolated);
  const empty = encodeChat({ text: "", recovery: null, receipts: [] }).primary;
  if (raw !== null) {
    sessionStorage.setItem(snapshotKey(owner), empty);
    raw = empty;
  }
  if (legacy !== null) {
    try {
      sessionStorage.setItem(legacyOpenings(owner), "[]");
      legacy = "[]";
    } catch {
      if (raw === null) {
        sessionStorage.setItem(snapshotKey(owner), empty);
        raw = empty;
      }
    }
  }
  if (damage.plain !== null) sessionStorage.removeItem(storageKey(owner, chatKey));
  return { owner, raw, isolated, legacy, plain: null, ...salvageChat(raw, legacy, null, isolated) };
}

function cleanLegacy(owner: string) {
  sessionStorage.removeItem(storageKey(owner, chatKey));
  sessionStorage.removeItem(legacyOpenings(owner));
}

// While a primary exists it wins on every reload, even after its last
// receipt settles. Commit edits and clears there before any cleanup.
function writeChat(owner: string, snapshot: ChatSnapshot, keepPrimary = false) {
  const key = snapshotKey(owner);
  const plain = storageKey(owner, chatKey);
  const protectedKey = lookupKey(owner);
  const constrained = keepPrimary || snapshot.recovery !== null || snapshot.receipts.length > 0;
  const primary = constrained || key in sessionStorage || protectedKey in sessionStorage || legacyOpenings(owner) in sessionStorage;
  let clearLookups = false;
  if (primary) {
    const encoded = encodeChat(snapshot);
    // Record the original ID before taking its text out of legacy storage.
    // On settlement commit the new editor before retiring the lookup.
    if (encoded.isolated !== null) sessionStorage.setItem(protectedKey, encoded.isolated);
    sessionStorage.setItem(key, encoded.primary);
    clearLookups = encoded.isolated === null && protectedKey in sessionStorage;
    if (clearLookups) sessionStorage.setItem(protectedKey, JSON.stringify({ text: "", lookups: [], recovery: null }));
  }
  try {
    if (clearLookups) sessionStorage.removeItem(protectedKey);
    if (constrained) cleanLegacy(owner);
    else {
      if (snapshot.text) sessionStorage.setItem(plain, snapshot.text);
      else sessionStorage.removeItem(plain);
      if (primary) {
        sessionStorage.removeItem(legacyOpenings(owner));
        sessionStorage.removeItem(key);
      }
    }
  } catch (error) {
    if (!primary) throw error;
    return cleanupFailure;
  }
  return cleanupError;
}

// Editing in place keeps withdrawal linked, but admission can no longer
// consume the new version. Replacing the draft leaves only the lookup.
function editedReceipts(receipts: Record<string, DraftReceipt>, edit?: { sessionId: string | null; text: string }) {
  const linked = Object.values(receipts).find(r => r.originalDraft || r.editedHere);
  if (!linked || linked.editedHere && linked.sessionId === edit?.sessionId) return receipts;
  return Object.fromEntries(Object.entries(receipts).map(([id, receipt]) => [id, {
    ...receipt, originalDraft: false,
    editedHere: receipt === linked && linked.kind !== "message" &&
      linked.sessionId === edit?.sessionId && linked.text === edit.text ? true as const : undefined,
  }]));
}

function withoutSession(snapshot: ChatSnapshot, sessionId: string, wasActive: boolean) {
  const owner = snapshot.recovery ?? snapshot.receipts.find(r => r.kind === "message" && r.originalDraft);
  const clear = owner ? owner.sessionId === sessionId : wasActive;
  const others = snapshot.receipts.filter(receipt => receipt.sessionId !== sessionId);
  const next = clear ? { text: "", recovery: null, receipts: others.map(receipt => ({ ...receipt, originalDraft: false, editedHere: undefined })) }
    : { ...snapshot, receipts: others };
  return { clear, next };
}

/** Clear all retired account entries, including Apps never opened this load. */
function clearAccounts(except?: string) {
  cleanupError = null;
  try {
    for (const { key, owner } of draftKeys()) {
      if (owner === except) continue;
      try { sessionStorage.removeItem(key); }
      catch { cleanupError = cleanupFailure; }
    }
  } catch { cleanupError = cleanupFailure; }
}

/** A record identity retires on account change or confirmed deletion. */
export class TextDraft {
  readonly store = createStore(() => ({ text: "", version: 0, saveError: null as string | null,
    damage: null as Damage | null, readError: null as string | null,
    recovery: null as Recovery | null, restorePending: false,
    // Only a binding loaded from tab storage lacks a current server decision.
    storedRecovery: null as Recovery | null,
    draftReceipts: {} as Record<string, DraftReceipt> }));
  private readonly key: string;
  private recoverable = true;
  // While damaged storage is protected from writes, a second read can
  // still contain lookups already settled in this record.
  private readonly settledLookups = new Set<string>();
  // Before identity, deletion advances the version but isn't an edit.
  // File selection protects local Files without replacing independent text.
  private edits: { text: boolean; sessionId: string | null } | null = null;
  constructor(key: string) { this.key = key; }
  current() { return records.get(this.key) === this; }
  private afterEdit(textEdited: boolean, replacement?: Recovery | null) {
    const { text, recovery, draftReceipts, restorePending, readError } = this.store.getState();
    const sessionId = useSessionStore.getState().activeSessionId;
    // Only uninterrupted edits in the saved target can inherit its constraints.
    // Navigation between the edit and /identity does not change the writer.
    if (!user() || restorePending || readError) this.edits = {
      text: textEdited || Boolean(this.edits?.text),
      sessionId: replacement === undefined && (!this.edits || this.edits.sessionId === sessionId) ? sessionId : null,
    };
    if (replacement !== undefined) return { recovery: replacement, draftReceipts: editedReceipts(draftReceipts) };
    return { recovery: recovery?.sessionId === sessionId ? recovery : null,
      draftReceipts: editedReceipts(draftReceipts, { sessionId, text }) };
  }
  edit(text: string, replacement?: Recovery | null) {
    if (!this.current()) return;
    this.recoverable = true;
    this.store.setState({ text, version: this.store.getState().version + 1, ...this.afterEdit(true, replacement) });
    this.save();
  }
  attachmentsEdited() {
    if (!this.current()) return;
    const { recovery, draftReceipts } = this.store.getState();
    const next = this.afterEdit(false);
    if (recovery === next.recovery && draftReceipts === next.draftReceipts) return;
    this.store.setState(next);
    this.save();
  }
  rememberSubmission(receipt: DraftReceipt) {
    if (!this.current()) return;
    if (this.edits) this.edits.sessionId = null;
    this.store.setState(state => ({
      recovery: state.recovery && { ...state.recovery, retryId: receipt.clientId },
      draftReceipts: { ...editedReceipts(state.draftReceipts), [draftReceiptKey(receipt)]: receipt } }));
    this.save();
  }
  recordOrdinarySubmission(receipt: DraftReceipt) {
    if (!this.current()) return;
    if (this.edits) this.edits.sessionId = null;
    this.recoverable = true;
    const stored: DraftReceipt = { ...receipt, kind: "message", ordinary: true, originalDraft: false };
    this.store.setState(state => ({
      text: "",
      version: state.version + 1,
      recovery: null,
      draftReceipts: { ...editedReceipts(state.draftReceipts), [draftReceiptKey(stored)]: stored },
    }));
    this.save();
  }
  discardOrdinaryReceipt(receipt: DraftReceipt): boolean {
    const state = this.store.getState();
    const id = draftReceiptKey(receipt);
    if (!this.current() || receipt.ordinary !== true || receipt.readOnly || state.draftReceipts[id] !== receipt) return false;
    const draftReceipts = { ...state.draftReceipts };
    delete draftReceipts[id];
    this.store.setState({ draftReceipts });
    this.save("Could not remove this local tracking record from tab storage. It may reappear after a refresh.");
    return true;
  }
  settleSubmission(receipt: DraftReceiptId, outcome: KnownOutcome): boolean {
    const state = this.store.getState();
    const id = draftReceiptKey(receipt);
    const original = state.draftReceipts[id];
    if (!this.current() || !original || original.readOnly) return false;
    if (state.restorePending && original.lookupOnly) this.settledLookups.add(id);
    const draftReceipts = { ...state.draftReceipts };
    if (original.kind === "message" && !original.lookupOnly && outcome === "readonly") {
      // A withdrawal may have been spent in another tab. Keep the original
      // for copying without making a later edit a retry of that withdrawal.
      draftReceipts[id] = { ...original, readOnly: true };
    } else delete draftReceipts[id];
    const consume = outcome === "settled" && original.originalDraft && (!original.text || state.text === original.text);
    let recovery = state.recovery;
    // Admission spends the source even if a later edit owns the composer.
    // Refusal leaves that edit eligible to retry the same source.
    const retry = recovery?.sessionId === original.sessionId && recovery.retryId === original.clientId;
    if (!original.lookupOnly && outcome === "recoverable" && (retry || original.editedHere || original.originalDraft && state.text === original.text)) {
      recovery = { sessionId: original.sessionId, clientId: original.clientId, requiredFiles: original.fileIds.length,
        opening: original.kind !== "message" };
    } else if (retry && recovery) {
      recovery = outcome === "rejected" && !original.lookupOnly ? { ...recovery, retryId: undefined } : null;
    }
    // A file-only submission may settle before or after unrelated saved
    // text arrives. It never consumes a text version in either order.
    this.store.setState(consume && original.text
      ? { text: "", version: state.version + 1, draftReceipts, recovery }
      : { draftReceipts, recovery });
    this.save();
    return consume;
  }
  discardReadOnly(receipt: DraftReceipt): boolean {
    const state = this.store.getState();
    const id = draftReceiptKey(receipt);
    if (!this.current() || !receipt.readOnly || state.draftReceipts[id] !== receipt) return false;
    const draftReceipts = { ...state.draftReceipts };
    delete draftReceipts[id];
    const clear = receipt.originalDraft && state.text === receipt.text;
    this.store.setState(clear ? { text: "", version: state.version + 1, draftReceipts } : { draftReceipts });
    this.save();
    return clear;
  }
  forgetSession(sessionId: string, wasActive: boolean) {
    if (!this.current()) return;
    const state = this.store.getState();
    const { clear, next } = withoutSession({ text: state.text, recovery: state.recovery,
      receipts: Object.values(state.draftReceipts) }, sessionId, wasActive);
    if (clear) this.recoverable = true;
    this.store.setState({ text: next.text, recovery: next.recovery, version: state.version + Number(clear),
      draftReceipts: Object.fromEntries(next.receipts.map(receipt => [draftReceiptKey(receipt), receipt])) });
    if (user() && !state.restorePending) { this.save(); return; }
    // Like App deletion, confirmation can precede /identity and even the
    // first mount. Filter in place without restoring any account's content.
    try {
      const owners = new Set<string>();
      for (const { owner, kind } of draftKeys()) {
        if (kind !== "application" && (!user() || owner === user())) owners.add(owner);
      }
      for (const owner of owners) {
        const { saved, damage } = readChat(owner);
        if (saved) {
          const saveError = writeChat(owner, withoutSession(saved, sessionId, wasActive).next);
          if (saveError) this.store.setState({ saveError });
        } else {
          const filtered = removeDamagedSession(damage, sessionId);
          if (filtered === damage) continue;
          // Only update the confirmation basis for the data we actually
          // observed. A concurrent replacement still requires a fresh check.
          if (state.damage?.owner === owner && state.damage.raw === damage.raw &&
              state.damage.isolated === damage.isolated &&
              state.damage.legacy === damage.legacy && state.damage.plain === damage.plain) {
            this.store.setState({ damage: filtered, saveError: filtered.staleLegacy ? cleanupFailure : cleanupError });
          }
        }
      }
    } catch { this.store.setState({ saveError: saveFailure }); }
  }
  restore() {
    const owner = user();
    if (!this.current()) return;
    try {
      if (!owner) {
        if (this.key === chatKey && hasChatConstraints()) this.store.setState({ restorePending: true });
        return;
      }
      const state = this.store.getState();
      if (this.key !== chatKey) {
        if (state.version) this.save();
        else {
          const saved = sessionStorage.getItem(storageKey(owner, this.key));
          // A submitted App draft deliberately has no tab copy. Identity
          // refresh must not erase its in-memory text while waiting for a receipt.
          if (saved !== null) this.recoverable = true;
          const text = saved ?? (this.recoverable ? "" : state.text);
          this.store.setState({ text, saveError: cleanupError, readError: null });
        }
        return;
      }
      const { saved, damage, primary } = readChat(owner);
      const loaded = saved ?? damage;
      if (this.settledLookups.size) {
        loaded.receipts = loaded.receipts.filter(r => !this.settledLookups.has(draftReceiptKey(r)));
        const { recovery } = loaded;
        if (recovery?.retryId && this.settledLookups.has(draftReceiptKey({ sessionId: recovery.sessionId, clientId: recovery.retryId }))) {
          loaded.recovery = null;
        }
      }
      if (damage) {
        const lookups = Object.fromEntries(damage.receipts.map(receipt => [draftReceiptKey(receipt), receipt]));
        const recovery = !this.edits || this.edits.sessionId === damage.recovery?.sessionId ? damage.recovery : state.recovery;
        this.store.setState({ damage, recovery, restorePending: true, readError: null,
          saveError: damage.staleLegacy ? cleanupFailure : cleanupError,
          draftReceipts: { ...lookups, ...state.draftReceipts } });
        return;
      }
      const edits = this.edits;
      const linked = !edits || saved.recovery?.sessionId === edits.sessionId;
      const text = edits?.text || saved.recovery && !linked ? state.text : saved.text;
      const recovery = linked ? saved.recovery : text === state.text ? state.recovery : null;
      const restored = Object.fromEntries(saved.receipts.map(receipt => [draftReceiptKey(receipt), receipt]));
      const draftReceipts = { ...restored, ...state.draftReceipts };
      // A legacy snapshot can contain several claims on the same composer.
      // Preserve each lookup, but never let an ambiguous claim clear an edit.
      const ambiguous = Object.values(draftReceipts).filter(receipt => receipt.originalDraft || receipt.editedHere).length > 1;
      const edit = !ambiguous && edits ? { sessionId: edits.sessionId, text: saved.text } : undefined;
      this.edits = null;
      this.store.setState({ text, recovery, storedRecovery: saved.recovery, damage: null, readError: null, restorePending: false, draftReceipts: ambiguous || edits
        ? { ...editedReceipts(restored, edit), ...state.draftReceipts } : draftReceipts, saveError: cleanupError });
      if (edits || ambiguous || this.settledLookups.size || Object.keys(state.draftReceipts).length) this.save();
      else if (primary) {
        try { cleanLegacy(owner); }
        catch { this.store.setState({ saveError: cleanupFailure }); }
      }
    } catch {
      let restorePending = this.key === chatKey;
      try { restorePending = this.key === chatKey && hasChatConstraints(owner); }
      catch { /* Cannot rule out a receipt if even key enumeration failed. */ }
      this.store.setState({ damage: null, readError: readFailure, restorePending });
    }
  }
  discardDamage(confirm: () => boolean) {
    const before = this.store.getState();
    const damage = before.damage;
    if (!damage || !this.current() || user() !== damage.owner || !confirm()) return false;
    const { owner } = damage;
    // State identity covers edits (including ABA), receipt settlement and
    // recovery changes, any of which can invalidate the user's decision.
    if (!this.current() || user() !== owner || before !== this.store.getState()) return false;
    try {
      if (sessionStorage.getItem(snapshotKey(owner)) !== damage.raw ||
          sessionStorage.getItem(lookupKey(owner)) !== damage.isolated ||
          sessionStorage.getItem(legacyOpenings(owner)) !== damage.legacy ||
          sessionStorage.getItem(storageKey(owner, chatKey)) !== damage.plain) {
        this.store.setState({ damage: null, readError: "The saved draft changed. Check it again before continuing." });
        return false;
      }
    } catch {
      this.store.setState({ damage: null, readError: readFailure });
      return false;
    }
    const { recovery } = before;
    const saved: ChatSnapshot = { text: before.text, recovery, receipts: Object.values(before.draftReceipts) };
    let saveError;
    try {
      // Commit even an empty replacement before deleting either fallback.
      saveError = writeChat(owner, saved, true);
    } catch {
      this.store.setState({ saveError: saveFailure });
      return false;
    }
    this.edits = null;
    this.settledLookups.clear();
    this.store.setState({ damage: null, restorePending: false, recovery, storedRecovery: recovery, saveError });
    return true;
  }
  private save(failureMessage = saveFailure) {
    const owner = user();
    if (!owner || !this.current() || this.store.getState().restorePending) return;
    try {
      const key = storageKey(owner, this.key), { text, recovery, draftReceipts } = this.store.getState();
      let saveError = cleanupError;
      if (this.key === chatKey) saveError = writeChat(owner, { text: this.recoverable ? text : "",
        recovery: this.recoverable ? recovery : null, receipts: Object.values(draftReceipts) });
      else if (this.recoverable && text) sessionStorage.setItem(key, text);
      else sessionStorage.removeItem(key);
      this.edits = null;
      this.settledLookups.clear();
      this.store.setState({ saveError, readError: null });
    } catch { this.store.setState({ saveError: failureMessage }); }
  }
  /** Submitted text stays in memory, but is no longer an unsent refresh draft. */
  consume(version: number) {
    if (!this.current() || this.store.getState().version !== version) return;
    this.recoverable = false;
    this.save();
  }
  /** The caller decides which outcomes allow recovery. Only the current record and version qualify. */
  restoreConsumed(version: number) {
    if (!this.current() || this.store.getState().version !== version) return;
    this.recoverable = true;
    this.save();
  }
  /** A retired composer cannot present a consumed command without its receipt context. */
  clearConsumed() {
    if (!this.recoverable) this.clear(this.store.getState().version);
  }
  clear(version: number): boolean {
    if (!this.current() || this.store.getState().version !== version) return false;
    this.edit("", null);
    return true;
  }
}

export const textDrafts = {
  get(kind: Kind, id: string): TextDraft {
    const key = JSON.stringify([kind, id]);
    let record = records.get(key);
    if (!record) { record = new TextDraft(key); records.set(key, record); record.restore(); }
    return record;
  },
  remove(kind: Kind, id: string) {
    const key = JSON.stringify([kind, id]);
    const record = records.get(key);
    record?.edit("");
    records.delete(key);
    // Confirmed deletion may arrive before /identity, or concern an unopened App.
    try {
      for (const { key: saved, owner, kind: savedKind, id: savedId } of draftKeys()) {
        if (savedKind === kind && savedId === id && (!user() || owner === user())) sessionStorage.removeItem(saved);
      }
    } catch {
      cleanupError = saveFailure;
      for (const current of records.values()) current.store.setState({ saveError: saveFailure });
    }
  },
};

useSessionStore.subscribe((state, before) => {
  if (state.accountGeneration !== before.accountGeneration || state.token !== before.token) {
    clearAccounts();
    records.clear();
  } else if (state.identity?.user_id && state.identity.user_id !== before.identity?.user_id) {
    clearAccounts(state.identity.user_id);
    for (const record of records.values()) record.restore();
  }
});
