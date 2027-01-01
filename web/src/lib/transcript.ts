import { accountFetch as fetch } from "./accountFetch";
import { useSessionStore, type MessagePageResult, type StreamingReadBasis } from "../stores/sessionStore";
import type { MessageInput } from "./turnOutcome";
import { sessions } from "./sessionList";
import { isRootCommit } from "./rootText";

const API = window.location.origin;

/** Apply the transcript half of a `GET /api/sessions/{id}` snapshot.
 *
 * Three places load a snapshot — selecting a session, the WebSocket reconnect
 * refetch, and the archived-session viewer — and each owes the store the same
 * messages, WS dedup baseline and cursor as one installation. The store owns
 * rejection, merging and publication so no caller can expose a partial baseline.
 */
export function applyTranscript(
  sessionId: string,
  data: Record<string, unknown>,
  streamingBasis?: StreamingReadBasis,
): boolean {
  const store = useSessionStore.getState();
  if (data.transcript_integrity === "duplicate_seq") {
    store.setMessages(sessionId, []);
    sessions.patch(sessionId, { transcript_integrity: "duplicate_seq" });
    return false;
  }
  const messages = (data.messages as MessageInput[]) || [];
  const snapshotHigh = typeof data.next_message_seq === "number"
    ? data.next_message_seq - 1 : Math.max(-1, ...messages.map((m) => m.seq ?? -1));
  const oldest = typeof data.oldest_loaded_seq === "number" ? data.oldest_loaded_seq : null;
  return store.installTranscript(sessionId, { messages, high: snapshotHigh, oldestSeq: oldest,
    pendingRoot: data.root_text_recheck === true && isRootCommit(data.root_text_commit) ?
      data.root_text_commit : undefined,
    hasMore: Boolean(data.has_more_messages) }, streamingBasis);
}

export type OlderMessagesResult = MessagePageResult | { state: "unneeded" | "in_flight" };
const inFlight = new Map<string, object>();

/** One reader owns the original observation and window. Ending a view frees
 * its read slot without allowing its late response to publish into a new view. */
export function observeOlderMessages(sessionId: string, presentation?: {
  ready: (signal: AbortSignal, current: () => boolean) => Promise<boolean>;
  beforeMerge: (pageSize: number, cursor: number) => boolean;
}) {
  const start = useSessionStore.getState();
  const lifetime = sessions.observe(sessionId, start);
  const identity = {};
  const oldest = start.oldestSeq[sessionId];
  const basis = { window: start.messageWindows[sessionId], beforeSeq: oldest as number };
  const controller = new AbortController();
  const current = () => !controller.signal.aborted && sessions.current(lifetime.observation) &&
    useSessionStore.getState().messageWindows[sessionId] === basis.window;
  let unsubscribe: (() => void) | undefined;
  const finish = () => {
    unsubscribe?.();
    if (inFlight.get(sessionId) === identity) inFlight.delete(sessionId);
    lifetime.finish();
  };
  const cancel = () => { controller.abort(); finish(); };
  const done = (async (): Promise<OlderMessagesResult> => {
    try {
      if (!sessionId || !start.token || !start.hasMoreMessages[sessionId] || typeof oldest !== "number" || oldest <= 0) return { state: "unneeded" };
      if (inFlight.has(sessionId)) return { state: "in_flight" };
      inFlight.set(sessionId, identity);
      // Connection changes publish store updates even when the same window survives.
      unsubscribe = useSessionStore.subscribe(() => {
        if (!current()) cancel();
      });
      const response = await fetch(`${API}/api/sessions/${encodeURIComponent(sessionId)}/messages?before_seq=${oldest}&view=browser`, {
        headers: { Authorization: `Bearer ${start.token}` }, signal: AbortSignal.any([controller.signal, AbortSignal.timeout(30_000)]),
      });
      if (!response.ok) throw new Error(`Could not load earlier messages (HTTP ${response.status}).`);
      const page = await response.json();
      if (!current()) return { state: "obsolete" };
      if (!Array.isArray(page.messages) || typeof page.has_more_messages !== "boolean" ||
          !(Number.isSafeInteger(page.oldest_loaded_seq) && page.oldest_loaded_seq >= 0 ||
            page.oldest_loaded_seq === null && !page.messages.length && !page.has_more_messages)) {
        throw new Error("Invalid history page.");
      }
      if (presentation) {
        const eligible = () => current() && useSessionStore.getState().oldestSeq[sessionId] === oldest;
        if (!await presentation.ready(controller.signal, eligible) || !eligible()) return { state: "obsolete" };
      }
      return useSessionStore.getState().prependMessages(sessionId, page.messages as MessageInput[],
        page.oldest_loaded_seq, page.has_more_messages, basis, presentation?.beforeMerge);
    } catch (error) {
      return current() ? { state: "failed", error: error instanceof Error ? error.message : String(error) } : { state: "obsolete" };
    } finally {
      finish();
    }
  })();
  return { done, current, cancel };
}
