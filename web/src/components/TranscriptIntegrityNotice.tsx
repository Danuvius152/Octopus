import { accountFetch as fetch } from "../lib/accountFetch";
import { downloadBlob } from "../lib/downloadBlob";
import { useEffect, useRef, useState } from "react";
import { useSessionStore } from "../stores/sessionStore";

export function TranscriptIntegrityNotice({ sessionId }: { sessionId: string }) {
  const [error, setError] = useState("");
  const [downloading, setDownloading] = useState(false);
  const activeExport = useRef<AbortController | null>(null);

  useEffect(() => {
    setError("");
    setDownloading(false);
    return () => {
      activeExport.current?.abort();
      activeExport.current = null;
    };
  }, [sessionId]);

  async function download() {
    activeExport.current?.abort();
    const controller = new AbortController();
    activeExport.current = controller;
    setDownloading(true);
    setError("");
    try {
      const response = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}/transcript-export`, {
        headers: { Authorization: `Bearer ${useSessionStore.getState().token}` },
        signal: controller.signal,
      });
      if (controller.signal.aborted) return;
      if (!response.ok) throw new Error("Could not export this transcript. Try again.");
      const blob = await response.blob();
      if (controller.signal.aborted) return;
      downloadBlob(blob, "transcript.jsonl");
    } catch (cause) {
      if (!controller.signal.aborted) {
        setError(cause instanceof Error ? cause.message : "Could not export this transcript.");
      }
    } finally {
      if (activeExport.current === controller) {
        activeExport.current = null;
      }
      if (!controller.signal.aborted) {
        setDownloading(false);
      }
    }
  }

  return <div role="alert" className="border-b border-border bg-muted/40 px-4 py-3 text-sm">
    <p>This transcript contains duplicate message sequence numbers. Its original rows
      are preserved. Conversation, paging and forks are paused until the history is reviewed.</p>
    <button type="button" className="mt-2 text-primary underline" disabled={downloading}
      onClick={() => void download()}>{downloading ? "Exporting…" : "Export all original rows"}</button>
    {error && <p className="mt-2 text-destructive">{error}</p>}
  </div>;
}
