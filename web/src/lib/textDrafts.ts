import { createStore } from "zustand/vanilla";
import { useSessionStore } from "../stores/sessionStore";
import type { classifySubmission } from "./submission";

type Kind = "application" | "chat";
export type OpeningReceipt = {
  sessionId: string; clientId: string; text: string; fileIds: string[];
  originalDraft: boolean; editedHere?: true;
};
type OpeningId = Pick<OpeningReceipt, "sessionId" | "clientId">;
type Recovery = { sessionId: string; clientId?: string; requiredFiles: number; opening: boolean; retryId?: string };
type KnownOutcome = Exclude<ReturnType<typeof classifySubmission>, "unknown">;
export const openingId = ({ sessionId, clientId }: OpeningId) => JSON.stringify([sessionId, clientId]);
const records = new Map<string, TextDraft>();
const prefix = "octopus.text-draft.v1:";
const saveFailure = "Text draft could not be saved in this tab. Keep a copy before refreshing.";
let cleanupError: string | null = null;
const user = () => {
  const state = useSessionStore.getState();
  return state.token ? state.identity?.user_id : null;
};
const storageKey = (owner: string, key: string) => prefix + JSON.stringify([owner, ...JSON.parse(key)]);
type ChatSnapshot = { text: string; recovery: Recovery | null; openings: OpeningReceipt[] };
const chatKey = JSON.stringify(["chat", "shared"]);
const snapshotKey = (owner: string) => storageKey(owner, JSON.stringify(["chat-snapshot", "shared"]));
const legacyOpenings = (owner: string) => storageKey(owner, JSON.stringify(["opening-receipts", "chat", "shared"]));

// The key alone must distinguish receipts and recovery from ordinary text
// before identity is known and when a stored value cannot be read.
function hasChatConstraints(owner?: string | null) {
  return Object.keys(sessionStorage).some(key => {
    if (!key.startsWith(prefix)) return false;
    const [account] = JSON.parse(key.slice(prefix.length));
    return (!owner || account === owner) && (key === snapshotKey(account) || key === legacyOpenings(account));
  });
}

function readChat(owner: string): ChatSnapshot {
  const saved = sessionStorage.getItem(snapshotKey(owner));
  if (saved !== null) return JSON.parse(saved);
  return { text: sessionStorage.getItem(storageKey(owner, chatKey)) ?? "", recovery: null,
    openings: JSON.parse(sessionStorage.getItem(legacyOpenings(owner)) ?? "[]") };
}

// A constrained snapshot takes precedence over plain text. Write its
// replacement first, so a failed transition cannot expose unguarded text.
function writeChat(owner: string, snapshot: ChatSnapshot) {
  const key = snapshotKey(owner);
  const plain = storageKey(owner, chatKey);
  if (snapshot.recovery || snapshot.openings.length) {
    sessionStorage.setItem(key, JSON.stringify(snapshot));
    sessionStorage.removeItem(plain);
    sessionStorage.removeItem(legacyOpenings(owner));
  } else {
    if (snapshot.text) sessionStorage.setItem(plain, snapshot.text);
    else sessionStorage.removeItem(plain);
    sessionStorage.removeItem(legacyOpenings(owner));
    sessionStorage.removeItem(key);
  }
}

// Editing in place keeps withdrawal linked, but admission can no longer
// consume the new version. Replacing the draft leaves only the lookup.
function editedOpenings(receipts: Record<string, OpeningReceipt>, edit?: { sessionId: string | null; text: string }) {
  const linked = Object.values(receipts).find(r => r.originalDraft || r.editedHere);
  if (!linked || linked.editedHere && linked.sessionId === edit?.sessionId) return receipts;
  return Object.fromEntries(Object.entries(receipts).map(([id, receipt]) => [id, {
    ...receipt, originalDraft: false,
    editedHere: receipt === linked && linked.sessionId === edit?.sessionId && linked.text === edit.text ? true as const : undefined,
  }]));
}

function withoutSession(snapshot: ChatSnapshot, sessionId: string, wasActive: boolean) {
  const clear = snapshot.recovery ? snapshot.recovery.sessionId === sessionId : wasActive;
  const others = snapshot.openings.filter(receipt => receipt.sessionId !== sessionId);
  const next = clear ? { text: "", recovery: null, openings: others.map(receipt => ({ ...receipt, originalDraft: false, editedHere: undefined })) }
    : { ...snapshot, openings: others };
  return { clear, next };
}

/** Clear all retired account entries, including Apps never opened this load. */
function clearAccounts(except?: string) {
  try {
    for (const key of Object.keys(sessionStorage)) {
      if (key.startsWith(prefix) && (!except || JSON.parse(key.slice(prefix.length))[0] !== except)) sessionStorage.removeItem(key);
    }
    cleanupError = null;
  } catch { cleanupError = saveFailure; }
}

/** A record identity retires on account change or confirmed deletion. */
export class TextDraft {
  readonly store = createStore(() => ({ text: "", version: 0, saveError: null as string | null,
    recovery: null as Recovery | null, restorePending: false,
    // Only a binding loaded from tab storage lacks a current server decision.
    storedRecovery: null as Recovery | null,
    openingReceipts: {} as Record<string, OpeningReceipt> }));
  private readonly key: string;
  private recoverable = true;
  // Before identity, deletion advances the version but isn't an edit.
  // File selection protects local Files without replacing independent text.
  private edits: { text: boolean; sessionId: string | null } | null = null;
  constructor(key: string) { this.key = key; }
  current() { return records.get(this.key) === this; }
  private afterEdit(textEdited: boolean, replacement?: Recovery | null) {
    const { text, recovery, openingReceipts } = this.store.getState();
    const sessionId = useSessionStore.getState().activeSessionId;
    // Only uninterrupted edits in the saved target can inherit its constraints.
    // Navigation between the edit and /identity does not change the writer.
    if (!user() || this.store.getState().restorePending) this.edits = {
      text: textEdited || Boolean(this.edits?.text),
      sessionId: replacement === undefined && (!this.edits || this.edits.sessionId === sessionId) ? sessionId : null,
    };
    if (replacement !== undefined) return { recovery: replacement, openingReceipts: editedOpenings(openingReceipts) };
    return { recovery: recovery?.sessionId === sessionId ? recovery : null,
      openingReceipts: editedOpenings(openingReceipts, { sessionId, text }) };
  }
  edit(text: string, replacement?: Recovery | null) {
    if (!this.current()) return;
    this.recoverable = true;
    this.store.setState({ text, version: this.store.getState().version + 1, ...this.afterEdit(true, replacement) });
    this.save();
  }
  openingAttachmentsEdited() {
    if (!this.current()) return;
    const { recovery, openingReceipts } = this.store.getState();
    const next = this.afterEdit(false);
    if (recovery === next.recovery && openingReceipts === next.openingReceipts) return;
    this.store.setState(next);
    this.save();
  }
  rememberOpening(receipt: OpeningReceipt) {
    if (!this.current()) return;
    if (this.edits) this.edits.sessionId = null;
    this.store.setState(state => ({
      recovery: state.recovery && { ...state.recovery, retryId: receipt.clientId },
      openingReceipts: { ...editedOpenings(state.openingReceipts), [openingId(receipt)]: receipt } }));
    this.save();
  }
  settleOpening(receipt: OpeningId, outcome: KnownOutcome): boolean {
    const state = this.store.getState();
    const id = openingId(receipt);
    const original = state.openingReceipts[id];
    if (!this.current() || !original) return false;
    const openingReceipts = { ...state.openingReceipts };
    delete openingReceipts[id];
    const consume = outcome === "settled" && original.originalDraft && (!original.text || state.text === original.text);
    let recovery = state.recovery;
    // Admission spends the source even if a later edit owns the composer.
    // Refusal leaves that edit eligible to retry the same source.
    const retry = recovery?.sessionId === original.sessionId && recovery.retryId === original.clientId;
    if (outcome === "recoverable" && (retry || original.editedHere || original.originalDraft && state.text === original.text)) {
      recovery = { sessionId: original.sessionId, clientId: original.clientId, requiredFiles: original.fileIds.length, opening: true };
    } else if (retry && recovery) {
      recovery = outcome === "rejected" ? { ...recovery, retryId: undefined } : null;
    }
    // A file-only submission may settle before or after unrelated saved
    // text arrives. It never consumes a text version in either order.
    this.store.setState(consume && original.text
      ? { text: "", version: state.version + 1, openingReceipts, recovery }
      : { openingReceipts, recovery });
    this.save();
    return consume;
  }
  forgetSession(sessionId: string, wasActive: boolean) {
    if (!this.current()) return;
    const state = this.store.getState();
    const { clear, next } = withoutSession({ text: state.text, recovery: state.recovery,
      openings: Object.values(state.openingReceipts) }, sessionId, wasActive);
    if (clear) this.recoverable = true;
    this.store.setState({ text: next.text, recovery: next.recovery, version: state.version + Number(clear),
      openingReceipts: Object.fromEntries(next.openings.map(receipt => [openingId(receipt), receipt])) });
    if (user() && !state.restorePending) { this.save(); return; }
    // Like App deletion, confirmation can precede /identity and even the
    // first mount. Filter in place without restoring any account's content.
    try {
      const owners = new Set<string>();
      for (const key of Object.keys(sessionStorage)) {
        if (!key.startsWith(prefix)) continue;
        const [owner] = JSON.parse(key.slice(prefix.length));
        owners.add(owner);
      }
      for (const owner of owners) {
        writeChat(owner, withoutSession(readChat(owner), sessionId, wasActive).next);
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
        else this.store.setState({ text: sessionStorage.getItem(storageKey(owner, this.key)) ?? "", saveError: cleanupError });
        return;
      }
      const saved = readChat(owner);
      const edits = this.edits;
      const linked = !edits || saved.recovery?.sessionId === edits.sessionId;
      const text = edits?.text || saved.recovery && !linked ? state.text : saved.text;
      const recovery = linked ? saved.recovery : text === state.text ? state.recovery : null;
      const restored = Object.fromEntries(saved.openings.map(receipt => [openingId(receipt), receipt]));
      const openingReceipts = { ...restored, ...state.openingReceipts };
      // A legacy snapshot can contain several claims on the same composer.
      // Preserve each lookup, but never let an ambiguous claim clear an edit.
      const ambiguous = Object.values(openingReceipts).filter(receipt => receipt.originalDraft || receipt.editedHere).length > 1;
      const edit = !ambiguous && edits ? { sessionId: edits.sessionId, text: saved.text } : undefined;
      this.edits = null;
      this.store.setState({ text, recovery, storedRecovery: saved.recovery, restorePending: false, openingReceipts: ambiguous || edits
        ? { ...editedOpenings(restored, edit), ...state.openingReceipts } : openingReceipts, saveError: cleanupError });
      if (edits || ambiguous || Object.keys(state.openingReceipts).length) this.save();
    } catch {
      let restorePending = this.store.getState().restorePending;
      try { restorePending = this.key === chatKey && hasChatConstraints(owner); }
      catch { /* Preserve a pending read if storage itself is inaccessible. */ }
      this.store.setState({ saveError: saveFailure, restorePending });
    }
  }
  private save() {
    const owner = user();
    if (!owner || !this.current() || this.store.getState().restorePending) return;
    try {
      const key = storageKey(owner, this.key), { text, recovery, openingReceipts } = this.store.getState();
      if (this.key === chatKey) writeChat(owner, { text: this.recoverable ? text : "",
        recovery: this.recoverable ? recovery : null, openings: Object.values(openingReceipts) });
      else if (this.recoverable && text) sessionStorage.setItem(key, text);
      else sessionStorage.removeItem(key);
      this.store.setState({ saveError: cleanupError });
    } catch { this.store.setState({ saveError: saveFailure }); }
  }
  /** Submitted text stays in memory, but is no longer an unsent refresh draft. */
  consume(version: number) {
    if (!this.current() || this.store.getState().version !== version) return;
    this.recoverable = false;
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
      for (const saved of Object.keys(sessionStorage)) {
        if (!saved.startsWith(prefix)) continue;
        const [owner, savedKind, savedId] = JSON.parse(saved.slice(prefix.length));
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
