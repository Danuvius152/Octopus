import type { components } from "../api/contracts";
import { useSessionStore } from "../stores/sessionStore";
import { accountFetch } from "./accountFetch";

export type ConversationHandoffSource = components["schemas"]["ConversationHandoffSource"];
export type ConversationHandoffDraft = components["schemas"]["ConversationHandoffDraft"];
export type ConversationHandoffSelection = Pick<ConversationHandoffSource, "request_id" | "attempt_id">;

export function isConversationHandoffSource(value: unknown): value is ConversationHandoffSource {
  if (!value || typeof value !== "object") return false;
  const source = value as Record<string, unknown>;
  return typeof source.session_id === "string" && source.session_id.length > 0 &&
    typeof source.revision === "string" && /^[0-9a-f]{64}$/.test(source.revision) &&
    (source.request_id == null || typeof source.request_id === "string") &&
    (source.attempt_id == null || typeof source.attempt_id === "string");
}

export async function readConversationHandoff(
  sessionId: string, workingDir: string, signal?: AbortSignal, selection?: ConversationHandoffSelection,
): Promise<ConversationHandoffDraft> {
  const token = useSessionStore.getState().token;
  const query = new URLSearchParams();
  if (selection?.request_id) {
    query.set("request_id", selection.request_id);
    if (selection.attempt_id) query.set("attempt_id", selection.attempt_id);
  }
  const response = await accountFetch(`/api/sessions/${encodeURIComponent(sessionId)}/handoff-draft${query.size ? `?${query}` : ""}`, {
    headers: { Authorization: `Bearer ${token}` }, signal,
  });
  if (!response.ok) {
    const reply = await response.json().catch(() => null) as { detail?: { code?: unknown; message?: unknown } } | null;
    if (reply?.detail?.code === "handoff_read_budget_exceeded" && typeof reply.detail.message === "string") {
      throw new Error(reply.detail.message);
    }
    throw new Error("Could not read the handoff draft from the original conversation.");
  }
  const draft = await response.json() as Partial<ConversationHandoffDraft> | null;
  if (!isConversationHandoffSource(draft?.source) || draft.source.session_id !== sessionId ||
      (selection?.request_id && selection.request_id !== draft.source.request_id) ||
      (selection?.request_id && selection.attempt_id && selection.attempt_id !== draft.source.attempt_id) ||
      draft.working_dir !== workingDir || typeof draft.prompt !== "string" ||
      (draft.acp_history_unverified != null && (!Array.isArray(draft.acp_history_unverified) ||
        !draft.acp_history_unverified.every((id) => typeof id === "string" && id.length > 0)))) {
    throw new Error("The handoff source or working directory changed. Check the original conversation.");
  }
  return { source: draft.source, working_dir: draft.working_dir, prompt: draft.prompt,
    acp_history_unverified: draft.acp_history_unverified };
}
