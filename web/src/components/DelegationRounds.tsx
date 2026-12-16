import { useEffect, useMemo, useState } from "react";
import { IconSubtask } from "@tabler/icons-react";
import { useShallow } from "zustand/react/shallow";
import { observeDelegations } from "../lib/delegationReads";
import { roundKey } from "../lib/delegationState";
import { useSessionStore } from "../stores/sessionStore";
import { DelegationRoundCard } from "./AgentDelegationRequestCard";
import { Button } from "./ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from "./ui/dialog";

const finishedLimit = 25;
type SessionState = ReturnType<typeof useSessionStore.getState>;

function finishedWindowKeys(state: SessionState, sessionId: string) {
  const members = new Set(state.delegationWindow[sessionId]);
  const finished = new Set<string>();
  for (const row of state.delegations[sessionId] ?? []) {
    if (row.state === "running") continue;
    const key = roundKey(row);
    if (members.has(key)) finished.add(key);
  }
  return finished;
}

// Hydration can start before a delivery, even while the dialog is closed.
// On entry confirm any excess. While open, only newly finished members
// need another confirmation, so an unchanged response cannot cause a loop.
function needsWindowConfirmation(sessionId: string, state: SessionState, previous?: SessionState) {
  const finished = finishedWindowKeys(state, sessionId);
  if (finished.size <= finishedLimit) return false;
  if (!previous) return true;
  const prior = finishedWindowKeys(previous, sessionId);
  return [...finished].some((key) => !prior.has(key));
}

export function DelegationRounds({ sessionId }: { sessionId: string }) {
  return <Dialog>
    <DialogTrigger asChild>
      <Button variant="ghost" size="icon" title="Delegation rounds" aria-label="Delegation rounds">
        <IconSubtask />
      </Button>
    </DialogTrigger>
    <DialogContent className="max-w-[min(32rem,95vw)] grid-cols-1">
      <DialogHeader className="pr-8">
        <DialogTitle>Delegation rounds</DialogTitle>
        <DialogDescription>All active rounds and the latest {finishedLimit} finished rounds, newest first.</DialogDescription>
      </DialogHeader>
      <RoundList sessionId={sessionId} />
    </DialogContent>
  </Dialog>;
}

function RoundList({ sessionId }: { sessionId: string }) {
  const scope = useSessionStore(useShallow((s) => [s.accountGeneration, s.token, s.connected, s.dispatchGeneration]));
  const rounds = useSessionStore((s) => s.delegations[sessionId]);
  const members = useSessionStore((s) => s.delegationWindow[sessionId]);
  const rows = useMemo(() => {
    const cache = new Map(rounds?.map((row) => [roundKey(row), row]));
    return (members ?? []).flatMap((key) => cache.get(key) ?? []);
  }, [rounds, members]);
  const [retry, setRetry] = useState(0);
  const [status, setStatus] = useState<"loading" | "ready" | "failed">("loading");
  useEffect(() => useSessionStore.subscribe((state, previous) => {
    if (state.delegations[sessionId] === previous.delegations[sessionId] &&
        state.delegationWindow[sessionId] === previous.delegationWindow[sessionId]) return;
    if (needsWindowConfirmation(sessionId, state, previous)) setRetry((count) => count + 1);
  }), [sessionId]);

  useEffect(() => {
    let current = true;
    const fresh = retry > 0 || needsWindowConfirmation(sessionId, useSessionStore.getState());
    const read = observeDelegations(sessionId, undefined, { fresh });
    void read.done.then((result) => {
      if (current) setStatus(result ? "ready" : "failed");
    }, () => { if (current) setStatus("failed"); });
    return () => { current = false; read.cancel(); };
  }, [sessionId, scope, retry]);

  return <>
    <Button variant="outline" size="sm" disabled={status === "loading"} onClick={() => {
      setStatus("loading");
      setRetry((count) => count + 1);
    }}>{status === "loading" ? "Loading rounds…" : "Refresh rounds"}</Button>
    {status === "failed" && <p role="alert">Could not confirm the current list.</p>}
    {status === "ready" && !rows.length && <p>No delegation rounds.</p>}
    {rows.map((row) => <DelegationRoundCard key={roundKey(row)} listed sessionId={sessionId}
      identity={row} agentName={row.target_agent_name} request={row.request} />)}
  </>;
}
