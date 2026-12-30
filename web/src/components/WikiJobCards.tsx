import { useCallback, useEffect, useRef, useState } from "react";
import { IconBook, IconCheck, IconAlertTriangle } from "@tabler/icons-react";
import type { WikiJobCard } from "../api";
import { useSessionStore } from "../stores/sessionStore";
import { isWikiJobComplete, reconcileWikiJobs, refreshWikiJobs, retireWikiJobs,
  useWikiGeneration, useWikiJobControl, useWikiReadObservation, wikiJobsAwaitingConfirmation, wikiReadGuard } from "../lib/wikiJobs";
import { WikiJobDetails } from "./WikiJobDetails";

const LABELS: Record<string, string> = {
  queued: "Queued", running: "Reviewing", interrupted: "Verifying original execution",
  completed: "Completed", completed_with_attention: "Needs review", attention: "Needs review",
  failed: "Failed", cancelled: "Cancelled",
};

function Card({ card, sessionId, generation, check, details, setDetails }: {
  details: boolean; setDetails: (open: boolean) => void;
  card: WikiJobCard; sessionId: string; generation: string | null; check: () => void;
}) {
  const { busy, error, receipt, submit, awaitingCard, unconfirmed } = useWikiJobControl(sessionId, card);
  const [missing, setMissing] = useState<{ card: WikiJobCard; generation: string | null } | null>(null);
  const setUnavailable = useCallback(() => setMissing({ card, generation }), [card, generation]);
  const currentUnavailable = card.current_state === "unavailable";
  const unavailable = currentUnavailable || (missing?.card === card && missing.generation === generation);
  const unsettled = ["pending", "attention", "unconfirmed"].includes(card.settlement_phase);
  const { total, completed, attention, failed } = card.progress;
  // A failed attempt can still hold reservations for its pending items.
  const cancel = ["queued", "running", "interrupted"].includes(card.status)
    || (card.status === "failed" && total > completed + attention + failed);
  return <article data-wiki-job={card.job_id} data-status={currentUnavailable ? "unavailable" : card.status}
    className="rounded-lg border border-border bg-muted/30 px-3 py-2 text-sm">
    <div className="flex items-start gap-2">
      <IconBook size={16} className="mt-0.5 shrink-0 text-primary" />
      <div className="min-w-0 flex-1">
        <div className="font-medium">Wiki maintenance · {currentUnavailable ? "Current state unavailable" : LABELS[card.status] ?? card.status}</div>
        {currentUnavailable && <p className="text-xs text-muted-foreground">Saved state: {LABELS[card.status] ?? card.status}</p>}
        {card.scope && <p className="line-clamp-2 text-muted-foreground" title={card.scope}>{card.scope}{card.scope_truncated ? "…" : ""}</p>}
      </div>
      {!currentUnavailable && (card.status === "completed" ? <IconCheck size={16} className="text-emerald-600" />
        : ["failed", "completed_with_attention", "attention"].includes(card.status) && <IconAlertTriangle size={16} className="text-destructive" />)}
    </div>
    <p className="mt-1 text-xs text-muted-foreground">
      {card.progress.completed}/{card.progress.total} items completed
      {card.progress.attention + card.progress.failed > 0 && ` · ${card.progress.attention + card.progress.failed} need review`}
      {(card.effects?.applied ?? 0) > 0 && ` · ${card.effects!.applied} accepted operations`}
    </p>
    {(card.effects?.index_pending ?? 0) > 0 && <p className="mt-1 text-xs">
      {card.current_index_pending === 0
        ? `Earlier versions without confirmed indexing (${card.effects!.index_pending}) are covered by later indexed versions.`
        : "Indexing is unconfirmed for one or more saved versions."}
    </p>}
    {unsettled && <p role="status" className="mt-1 text-xs">
      {card.settlement_phase === "pending" ? "Cancellation requested; waiting for the original execution to retire."
        : "Original execution or result recording is unconfirmed. Retry is blocked."}
    </p>}
    {(card.recording_pending ?? 0) > 0 && !unsettled && <p className="mt-1 text-xs">Original result recording needs verification; recovery uses the original request.</p>}
    {card.error && <p className="mt-1 whitespace-pre-wrap break-words text-xs text-destructive">{card.error}{card.error_truncated ? "…" : ""}</p>}
    {card.outcome_refs.length > 0 && <details className="mt-1 text-xs">
      <summary className="cursor-pointer">Saved outputs ({card.outcome_count})</summary>
      <ul className="mt-1 space-y-1">{card.outcome_refs.map((ref) => <li key={`${ref.doc_id}/${ref.path}/${ref.revision}`} className="break-all">
        {ref.path} <span className="text-muted-foreground" title={ref.revision}>{ref.revision.slice(0, 12)}</span>
      </li>)}</ul>
      {card.outcome_refs_truncated && <p>This card shows a limited output summary.</p>}
    </details>}
    <div className="mt-2 flex gap-3 text-xs">
      {cancel && !unavailable && <button type="button" disabled={busy || awaitingCard || !generation} onClick={() => void submit("cancel")} className="text-destructive disabled:opacity-50">Cancel maintenance</button>}
      {!details && !unavailable && <button type="button" onClick={() => setDetails(true)} className="text-primary">Task details</button>}
    </div>
    {unavailable && <p role="status" className="mt-1 text-xs">{currentUnavailable
      ? "Current task state is unavailable. The saved summary remains here."
      : "Task details are unavailable. The saved summary remains here."}</p>}
    {details && !unavailable && <WikiJobDetails key={generation} card={card} sessionId={sessionId} check={check}
      close={() => setDetails(false)} setUnavailable={setUnavailable} />}
    {receipt && <p role="status" className="mt-1 text-xs">{receipt}</p>}
    {awaitingCard && !busy && <p className="text-xs">Current task state is unconfirmed.</p>}
    {error && <p role="alert" className="mt-1 text-xs text-destructive">{error}</p>}
    {unconfirmed && <button type="button" onClick={check} className="text-xs text-primary">Check task state</button>}
  </article>;
}

export function WikiJobCards({ sessionId }: { sessionId: string }) {
  const account = useSessionStore((state) => state.accountGeneration);
  const mainView = useSessionStore((state) => state.mainView);
  const generation = useWikiGeneration(sessionId);
  const observation = useWikiReadObservation();
  const cards = useSessionStore((state) => state.wikiJobs[sessionId]);
  const refreshError = useSessionStore((state) => state.wikiJobReadErrors[sessionId]);
  const awaitingConfirmation = useSessionStore((state) => wikiJobsAwaitingConfirmation(state, sessionId));
  const view = useRef<AbortController | null>(null);
  const [error, setError] = useState("");
  const [offset, setOffset] = useState(0);
  const [more, setMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [showCompleted, setShowCompleted] = useState(false);
  const [opened, setOpened] = useState<Set<string>>(() => new Set());
  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    view.current = controller;
    setLoading(false); setOffset(0); setMore(false); setError("");
    if (mainView !== "chat") return () => { controller.abort(); };
    const request = reconcileWikiJobs(sessionId);
    void request.then((count) => {
      if (active) { setOffset(count); setMore(count === 30); setError(""); }
    }).catch(() => {});
    return () => { active = false; controller.abort(); retireWikiJobs(sessionId, request); };
  }, [sessionId, mainView, observation, refresh]);
  const loadMore = async () => {
    const current = wikiReadGuard();
    const signal = view.current?.signal;
    setLoading(true);
    try {
      const count = await refreshWikiJobs(sessionId, offset, signal);
      if (!current() || signal?.aborted) return;
      setOffset(offset + count); setMore(count === 30); setError("");
    } catch (failure) { if (current() && !signal?.aborted) setError(failure instanceof Error ? failure.message : "Could not load Wiki maintenance."); }
    finally { if (current() && !signal?.aborted) setLoading(false); }
  };
  if (!cards?.length && !error && !refreshError) return null;
  // Keep an open observer in its original keyed list until the user closes it.
  const key = (card: WikiJobCard) => `${sessionId}/${account}/${card.vault_id}/${card.job_id}`;
  const completed = cards?.filter(isWikiJobComplete) ?? [];
  const check = () => setRefresh((value) => value + 1);
  const renderCard = (card: WikiJobCard) => {
    const id = key(card);
    return <Card key={id} card={card} sessionId={sessionId} generation={generation} check={check}
      details={opened.has(id)} setDetails={(open) => setOpened((previous) => {
        const next = new Set(previous);
        if (open) next.add(id);
        else next.delete(id);
        return next;
      })} />;
  };
  return <section aria-label="Wiki maintenance tasks" className="max-h-64 overflow-y-auto space-y-2 pb-2">
    {!generation && <p role="status" className="text-xs">Waiting for session details to enable maintenance controls. Reopen the chat if loading fails.</p>}
    {[
      ...(cards ?? []).filter((card) => !isWikiJobComplete(card)).map(renderCard),
      completed.length > 0 &&
      <button key="completed" type="button" aria-expanded={showCompleted} onClick={() => setShowCompleted(!showCompleted)} className="text-xs text-muted-foreground">
        Completed maintenance ({completed.length} loaded)
      </button>,
      ...completed.filter((card) => showCompleted || opened.has(key(card))).map(renderCard),
    ]}
    {more && <button type="button" disabled={loading} onClick={() => void loadMore()} className="text-xs text-primary">More maintenance tasks</button>}
    {refreshError && <p role="status" className="text-xs text-destructive">State refresh failed: {refreshError}</p>}
    {(refreshError || awaitingConfirmation) &&
      <button type="button" onClick={check} className="text-primary">Refresh task state</button>
    }
    {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
  </section>;
}
