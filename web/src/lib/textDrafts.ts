import { createStore } from "zustand/vanilla";
import { useSessionStore } from "../stores/sessionStore";

type Kind = "application" | "chat";
export type OpeningReceipt = { sessionId: string; clientId: string; text: string; fileIds: string[]; originalDraft: boolean };
type OpeningId = Pick<OpeningReceipt, "sessionId" | "clientId">;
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
function saveOpenings(key: string, receipts: OpeningReceipt[]) {
  if (receipts.length) sessionStorage.setItem(key, JSON.stringify(receipts));
  else sessionStorage.removeItem(key);
}
const editedOpenings = (receipts: Record<string, OpeningReceipt>) =>
  Object.values(receipts).some(receipt => receipt.originalDraft)
    ? Object.fromEntries(Object.entries(receipts).map(([id, receipt]) => [id, { ...receipt, originalDraft: false }]))
    : receipts;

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
    openingReceipts: {} as Record<string, OpeningReceipt> }));
  private readonly key: string;
  private recoverable = true;
  // File edits and file-only submissions can precede /identity without
  // changing the text version. A restored receipt cannot own those Files.
  private attachmentsEdited = false;
  constructor(key: string) { this.key = key; }
  current() { return records.get(this.key) === this; }
  edit(text: string) {
    if (!this.current()) return;
    this.recoverable = true;
    this.store.setState(state => ({ text, version: state.version + 1,
      openingReceipts: editedOpenings(state.openingReceipts) }));
    this.save();
  }
  openingAttachmentsEdited() {
    if (!this.current()) return;
    this.attachmentsEdited = true;
    if (!Object.values(this.store.getState().openingReceipts).some(receipt => receipt.originalDraft)) return;
    this.store.setState(state => ({ openingReceipts: editedOpenings(state.openingReceipts) }));
    this.save();
  }
  rememberOpening(receipt: OpeningReceipt) {
    if (!this.current()) return;
    this.store.setState(state => ({ openingReceipts: { ...editedOpenings(state.openingReceipts), [openingId(receipt)]: receipt } }));
    this.save();
  }
  settleOpening(receipt: OpeningId, admitted: boolean): boolean {
    const state = this.store.getState();
    const id = openingId(receipt);
    const original = state.openingReceipts[id];
    if (!this.current() || !original) return false;
    const openingReceipts = { ...state.openingReceipts };
    delete openingReceipts[id];
    const consume = admitted && original.originalDraft && (!original.text || state.text === original.text);
    // A file-only submission may settle before or after unrelated saved
    // text arrives. It never consumes a text version in either order.
    this.store.setState(consume && original.text
      ? { text: "", version: state.version + 1, openingReceipts }
      : { openingReceipts });
    this.save();
    return consume;
  }
  private openingKey(owner: string) {
    return storageKey(owner, JSON.stringify(["opening-receipts", ...JSON.parse(this.key)]));
  }
  forgetSession(sessionId: string, wasActive: boolean) {
    if (!this.current()) return;
    const state = this.store.getState();
    const retained = Object.fromEntries(Object.entries(state.openingReceipts)
      .filter(([, receipt]) => receipt.sessionId !== sessionId));
    if (wasActive) {
      this.recoverable = true;
      this.store.setState({ text: "", version: state.version + 1, openingReceipts: editedOpenings(retained) });
    } else this.store.setState({ openingReceipts: retained });
    if (user()) { this.save(); return; }
    // Like App deletion, confirmation can precede /identity and even the
    // first mount. Filter in place without restoring any account's content.
    try {
      for (const key of Object.keys(sessionStorage)) {
        if (!key.startsWith(prefix)) continue;
        const [owner] = JSON.parse(key.slice(prefix.length));
        if (wasActive && key === storageKey(owner, this.key)) sessionStorage.removeItem(key);
        if (key === this.openingKey(owner)) {
          const saved: OpeningReceipt[] = JSON.parse(sessionStorage.getItem(key) ?? "[]");
          const others = saved.filter(receipt => receipt.sessionId !== sessionId);
          saveOpenings(key, wasActive ? others.map(receipt => ({ ...receipt, originalDraft: false })) : others);
        }
      }
    } catch { this.store.setState({ saveError: saveFailure }); }
  }
  restore() {
    const owner = user();
    if (!owner || !this.current()) return;
    try {
      const state = this.store.getState();
      const text = state.version ? state.text : sessionStorage.getItem(storageKey(owner, this.key)) ?? "";
      const saved: OpeningReceipt[] = JSON.parse(sessionStorage.getItem(this.openingKey(owner)) ?? "[]");
      const restored = Object.fromEntries(saved.map(receipt => [openingId(receipt), receipt]));
      const openingReceipts = { ...restored, ...state.openingReceipts };
      // A legacy snapshot can contain several claims on the same composer.
      // Preserve each lookup, but never let an ambiguous claim clear an edit.
      const ambiguous = Object.values(openingReceipts).filter(receipt => receipt.originalDraft).length > 1;
      this.store.setState({ text, openingReceipts: ambiguous || state.version || this.attachmentsEdited
        ? { ...editedOpenings(restored), ...state.openingReceipts } : openingReceipts, saveError: cleanupError });
      if (state.version || saved.length || Object.keys(state.openingReceipts).length) this.save();
    } catch { this.store.setState({ saveError: saveFailure }); }
  }
  private save() {
    const owner = user();
    if (!owner || !this.current()) return;
    try {
      const key = storageKey(owner, this.key), { text, openingReceipts } = this.store.getState();
      if (this.recoverable && text) sessionStorage.setItem(key, text);
      else sessionStorage.removeItem(key);
      saveOpenings(this.openingKey(owner), Object.values(openingReceipts));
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
    this.edit("");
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
