import { useCallback, useEffect, useState } from "react";
import { foldAcpCompactions, isAcpCompactionPatch, type AcpCompactionObservation, type AcpCompactionPatch,
  type AcpCompactionView } from "../lib/acpCompaction";
import { useSessionStore } from "../stores/sessionStore";
import { parseSavedMessage, useSavedRead } from "./MessageDetails";

const labels = new Map([
  ["in_progress", "Compacting context"],
  ["completed", "Context compaction completed"],
  ["failed", "Context compaction failed"],
  ["cancelled", "Context compaction cancelled"],
]);

function SavedCompactionObservation({ sessionId, row, onRead }: {
  sessionId: string; row: AcpCompactionObservation; onRead: (seq: number, patch: AcpCompactionPatch | undefined) => void;
}) {
  const seq = row.seq!;
  const source = row.runtime_metadata?.record?.source;
  const native = source?.kind === "acp" ? source : undefined;
  const id = row.compaction.compaction_id;
  const mode = row.compaction.mode;
  const nativeSession = native?.session_id;
  const root = native?.root_session_id;
  const generation = native?.connection_generation;
  const parse = useCallback((value: unknown) => {
    const body = parseSavedMessage(value, seq);
    const origin = body.runtime_metadata?.record?.source;
    if (body.role !== "system" || body.type !== "native_compaction" || !isAcpCompactionPatch(body.content) ||
        body.content.compaction_id !== id || body.content.mode !== mode || origin?.kind !== "acp" ||
        origin.session_id !== nativeSession || origin.root_session_id !== root || origin.connection_generation !== generation) {
      throw new Error("The saved observation does not match this compaction.");
    }
    return body;
  }, [seq, id, mode, nativeSession, root, generation]);
  const expected = `/api/sessions/${encodeURIComponent(sessionId)}/messages/${seq}`;
  const hasDetailRef = row.detail_ref === expected;
  const detail = useSavedRead(sessionId, hasDetailRef ? `${expected}?view=browser` : undefined, parse, { enabled: hasDetailRef });
  const patch = isAcpCompactionPatch(detail.body?.content) ? detail.body.content : undefined;
  useEffect(() => {
    if (patch) {
      onRead(seq, patch);
      return () => onRead(seq, undefined);
    }
  }, [onRead, patch, seq]);
  if (patch) return null;
  const action = detail.busy ? "Loading saved compaction…" : detail.error ? "Retry saved compaction" : "View full saved compaction";
  return <div className="mt-1">
    {detail.error && <p role="alert">{detail.error}</p>}
    <button type="button" className="underline" aria-label={`${action} at message ${seq}`}
      disabled={detail.busy} onClick={detail.load}>
      {action}
    </button>
  </div>;
}

type SummaryProps = { sessionId: string; view: AcpCompactionView };

export function AcpCompactionSummary({ sessionId, view }: SummaryProps) {
  const account = useSessionStore((state) => state.accountGeneration);
  const window = useSessionStore((state) => state.messageWindows[sessionId]);
  const [saved, setSaved] = useState<{ account: number; window: typeof window; sessionId: string;
    entity: string; bodies: Map<number, AcpCompactionPatch> }>();
  const entity = view.key;
  const onRead = useCallback((seq: number, patch: AcpCompactionPatch | undefined) => {
    setSaved((previous) => {
      const scope = useSessionStore.getState();
      if (scope.accountGeneration !== account || scope.messageWindows[sessionId] !== window) return previous;
      const current = previous?.account === account && previous.window === window && previous.sessionId === sessionId &&
        previous.entity === entity ? previous.bodies : undefined;
      if (!patch && !current?.has(seq)) return previous;
      const next = new Map(current);
      if (patch) next.set(seq, patch);
      else next.delete(seq);
      return { account, window, sessionId, entity, bodies: next };
    });
  }, [account, window, sessionId, entity]);
  const bodies = saved?.account === account && saved.window === window && saved.sessionId === sessionId &&
    saved.entity === entity ? saved.bodies : undefined;
  const summary = foldAcpCompactions(view.records, bodies);
  const previews = view.records.filter((row) => row.body_state === "preview" && row.seq != null && row.detail_ref);
  const label = labels.get(summary.status ?? "") ?? "Context compaction";
  if (!summary.blocks.length && !summary.error && !summary.incomplete && !previews.length) return <p>{label}</p>;
  return <details>
    <summary>{label}</summary>
    {summary.error && <p className="mt-1 whitespace-pre-wrap break-words">{summary.error}</p>}
    {summary.incomplete && <p className="mt-1">The replacement summary could not be collected.</p>}
    <div className="mt-1 whitespace-pre-wrap break-words">
      {summary.blocks.map((block, index) => typeof block.text === "string" && block.type === "text"
        ? <span key={index}>{block.text}</span>
        : <span key={index} className="block">{typeof block.name === "string" ? block.name : `Summary content (${String(block.type)})`}</span>)}
    </div>
    {previews.map((row) => <SavedCompactionObservation key={JSON.stringify([row.seq, row.detail_ref])}
      sessionId={sessionId} row={row} onRead={onRead} />)}
  </details>;
}
