import { accountFetch as fetch } from "../lib/accountFetch";
import { useEffect, useRef, useState } from "react";
import { useSessionStore, hasTranscriptBaseline } from "../stores/sessionStore";
import { observeSession } from "../lib/hydrateSession";
import { Button } from "./ui/button";
import type { SubmissionReply } from "../lib/submission";

export type CancelCompact = (sessionId: string, requestId: string, generation: string) => void | Promise<SubmissionReply>;

const SOURCE_LABELS: Record<string, string> = {
  human: "You", bg: "Background task", delegation: "Agent",
  schedule: "Schedule", app: "App",
};

const STEER_QUEUE_REASONS = new Map([
  ["steer_pending_limit", "The running turn has too many pending steering inputs."],
  ["steer_retention_limit", "The running turn reached its steering limit."],
  ["managed_return_inline", "Waiting to send to the running turn"],
]);

/** Render the server's queue order and change the gate only on explicit Resume. */
export function DispatchQueue({ sessionId, readOnly = false, archived = false, onCancelCompact }: {
  sessionId: string; readOnly?: boolean; archived?: boolean;
  onCancelCompact?: CancelCompact;
}) {
  const snapshot = useSessionStore((s) => s.dispatchStates[sessionId]);
  const unavailable = useSessionStore((s) => s.dispatchUnavailable[sessionId]);
  const hasBaseline = useSessionStore((s) => hasTranscriptBaseline(s, sessionId));
  const transcriptReadError = useSessionStore((s) => s.transcriptReadErrors[sessionId]);
  const accountGeneration = useSessionStore((s) => s.accountGeneration);
  const [resuming, setResuming] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const [cancelling, setCancelling] = useState<string | null>(null);
  const [error, setError] = useState("");
  const retryRef = useRef<ReturnType<typeof observeSession> | null>(null);
  const items = snapshot?.items ?? [];
  const paused = snapshot?.paused ?? false;
  const compacting = snapshot?.active_operation === "compact";
  const inlineReturnWaiting = items.some((item) => item.reason_code === "managed_return_inline");

  useEffect(() => () => {
    retryRef.current?.cancel();
    retryRef.current = null;
    setRetrying(false);
  }, [sessionId, accountGeneration]);

  const retry = () => {
    if (retryRef.current) return;
    const read = observeSession(sessionId, "complete", { fresh: true });
    retryRef.current = read;
    setRetrying(true);
    void read.done.catch(() => {}).finally(() => {
      if (retryRef.current === read) {
        retryRef.current = null;
        setRetrying(false);
      }
    });
  };

  const cancelCompact = async (requestId: string, generation: string) => {
    setCancelling(requestId);
    setError("");
    try {
      await onCancelCompact?.(sessionId, requestId, generation);
    } catch {
      setError("Cancellation could not be confirmed. Refresh the queue before trying again.");
    } finally {
      setCancelling(null);
    }
  };

  const resume = async () => {
    const store = useSessionStore.getState();
    if (store.dispatchUnavailable[sessionId]) return;
    setResuming(true);
    setError("");
    try {
      const response = await fetch(`${window.location.origin}/api/sessions/${encodeURIComponent(sessionId)}/dispatch/resume`, {
        method: "POST", headers: { Authorization: `Bearer ${store.token}` },
      });
      const data = await response.json();
      if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Could not resume processing.");
      store.applyDispatchState(sessionId, data, store);
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Could not resume processing.");
    } finally {
      setResuming(false);
    }
  };

  if (archived) return null;
  if (!snapshot && !unavailable) return <p role="status" className="px-4 py-2 text-xs text-muted-foreground">Loading queue state…</p>;
  if (!unavailable && !paused && items.length === 0 && !compacting) return null;
  const showRetry = hasBaseline || !transcriptReadError;
  return <div className="queue-list shrink-0 border-t border-border bg-muted/30 px-4 py-2 text-xs space-y-1"
    aria-label="Queued messages">
    {unavailable && <div role="alert" className="flex flex-wrap items-center gap-2 text-destructive">
      <span>Queue state unavailable. Current processing state could not be confirmed.</span>
      {showRetry && <Button type="button" size="sm" variant="outline" className="h-7"
        disabled={retrying} onClick={retry}>
        {retrying ? "Retrying…" : "Retry queue state"}
      </Button>}
    </div>}
    {compacting && <p role="status">Compacting native context…</p>}
    <div className="queue-list-label flex flex-wrap items-center justify-between gap-2 text-muted-foreground mb-2">
      <span>{paused ? `Paused · ${items.length} pending` : inlineReturnWaiting ? `Queued (${items.length})`
        : `Queued (${items.length}) — will fire after the current turn`}</span>
      {paused && !readOnly && <Button type="button" size="sm" variant="outline"
        className="btn-resume-dispatch h-8" disabled={unavailable || resuming} onClick={resume}>
        {resuming ? "Resuming…" : "Resume processing"}
      </Button>}
    </div>
    {items.map((item) => <div className="queue-item flex items-start gap-2 text-foreground" key={item.request_id}>
      <span className="queue-dot text-muted-foreground shrink-0">›</span>
      {item.source && <span className="queue-source shrink-0 text-muted-foreground">
        {SOURCE_LABELS[item.source] ?? item.source}{item.priority ? " · Priority" : ""}
      </span>}
      <span className="queue-content truncate">{item.summary}</span>
      {item.reason_code && <span className="text-muted-foreground">{STEER_QUEUE_REASONS.get(item.reason_code)}</span>}
      {item.operation === "compact" && <>
        <span className="text-muted-foreground">Waiting to compact after current work</span>
        {!readOnly && onCancelCompact && <Button type="button" size="sm" variant="outline"
          className="h-7" aria-label="Cancel pending compaction" disabled={unavailable || cancelling === item.request_id}
          onClick={() => cancelCompact(item.request_id, snapshot!.generation)}>
          {cancelling === item.request_id ? "Cancelling…" : "Cancel"}
        </Button>}
      </>}
    </div>)}
    {error && <div role="alert" className="text-destructive">{error}</div>}
  </div>;
}
