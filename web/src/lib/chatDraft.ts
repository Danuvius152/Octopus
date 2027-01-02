import { sessions } from "./sessionList";
import { textDrafts, type DraftReceipt, type TextDraft } from "./textDrafts";
import { useSessionStore } from "../stores/sessionStore";

export const chatDraft = () => textDrafts.get("chat", "shared");
export const chatDraftOccupied = (draft: ReturnType<TextDraft["store"]["getState"]>) =>
  Boolean(draft.restorePending || draft.text || draft.recovery);
let prefill: { id: string | null; record: TextDraft; version: number; handled: boolean } | null = null;

/** One current selection, sharing the composer's life across view remounts. */
export function prefillChatDraft(record: TextDraft, id: string | null, prompt: string | null | undefined) {
  if (!prefill || prefill.id !== id || prefill.record !== record) {
    prefill = { id, record, version: record.store.getState().version, handled: false };
  }
  const draft = record.store.getState();
  if (!id || !prompt || !useSessionStore.getState().identity?.user_id || draft.restorePending || prefill.handled) return;
  prefill.handled = true;
  if (draft.version === prefill.version && !chatDraftOccupied(draft) &&
      !Object.values(draft.draftReceipts).some(receipt => receipt.sessionId === id || receipt.originalDraft || receipt.editedHere)) record.edit(prompt);
}

export function rememberChatSubmission(record: TextDraft, receipt: DraftReceipt) {
  // A file-only send uses this selection's prefill opportunity even if
  // the receipt settles before identity and no text version was edited.
  if (prefill?.record === record && prefill.id === receipt.sessionId) prefill.handled = true;
  record.rememberSubmission(receipt);
}

export function recordOrdinaryChatSubmission(record: TextDraft, receipt: DraftReceipt) {
  if (prefill?.record === record && prefill.id === receipt.sessionId) prefill.handled = true;
  record.recordOrdinarySubmission(receipt);
}

// Deletion remains effective while ChatView is absent. Keep the shared record
// alive so a mounted composer can continue editing the next version.
sessions.onDeleted((id, wasActive) => chatDraft().forgetSession(id, wasActive));
