import { useEffect, useMemo, useState } from "react";
import { IconSubtask } from "@tabler/icons-react";
import { useShallow } from "zustand/react/shallow";
import { observeDelegations, onDelegationWindowChange } from "../lib/delegationReads";
import { sessions } from "../lib/sessionList";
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
  const scope = useSessionStore(useShallow((s) => [s.accountGeneration, s.token, s.connected, s.dispatchGeneration,
    sessions.connectionGeneration] as const));
  const [account] = useState(scope[0]);
  const rounds = useSessionStore((s) => s.delegations[sessionId]);
  const members = useSessionStore((s) => s.delegationWindow[sessionId]);
  const rows = useMemo(() => {
    const cache = new Map(rounds?.map((row) => [roundKey(row), row]));
    return (members ?? []).flatMap((key) => cache.get(key) ?? []);
  }, [rounds, members]);
  const [retry, setRetry] = useState(0);
  const [result, setResult] = useState<{ scope: typeof scope; status: "loading" | "ready" | "failed" }>();
  const status = result?.scope === scope ? result.status : "loading";

  useEffect(() => {
    if (!scope[1] || account !== scope[0]) return;
    const source = sessions.capture();
    let current = true;
    let dirty = false;
    let read: ReturnType<typeof observeDelegations> | undefined;
    const eligible = () => current && sessions.current(source) && useSessionStore.getState().accountGeneration === account &&
      useSessionStore.getState().token === scope[1] && useSessionStore.getState().connected === scope[2];
    const load = async (fresh: boolean) => {
      if (!eligible()) return;
      dirty = false;
      read = observeDelegations(sessionId, undefined, { fresh });
      const rows = await read.done.catch(() => null);
      read = undefined;
      if (!eligible()) return;
      // An earlier collection may predate the event. Confirm once after the
      // current read, even when that snapshot missed the new work entirely.
      if (dirty) void load(true);
      else setResult({ scope, status: rows ? "ready" : "failed" });
    };
    const seen = new Set<string>();
    const invalidate = (key: string, phase: "started" | "finished") => {
      const notice = phase + key;
      if (!eligible() || seen.has(notice)) return;
      seen.add(notice);
      if (seen.size > finishedLimit * 2) seen.delete(seen.values().next().value!);
      if (dirty) return;
      dirty = true;
      setResult({ scope, status: "loading" });
      if (!read) void Promise.resolve().then(() => load(true));
    };
    const stopNotices = onDelegationWindowChange((parent, key, phase) => {
      if (parent !== sessionId || useSessionStore.getState().delegationWindow[sessionId]?.includes(key)) return;
      invalidate(key, phase);
    });
    const unsubscribe = useSessionStore.subscribe((state, previous) => {
      if (state.delegations[sessionId] === previous.delegations[sessionId] &&
          state.delegationWindow[sessionId] === previous.delegationWindow[sessionId]) return;
      const finished = finishedWindowKeys(state, sessionId);
      if (finished.size <= finishedLimit) return;
      const prior = finishedWindowKeys(previous, sessionId);
      for (const key of finished) if (!prior.has(key)) invalidate(key, "finished");
    });
    const finished = finishedWindowKeys(useSessionStore.getState(), sessionId);
    if (finished.size > finishedLimit) for (const key of finished) seen.add("finished" + key);
    void load(retry > 0 || finished.size > finishedLimit);
    return () => { current = false; unsubscribe(); stopNotices(); read?.cancel(); };
  }, [sessionId, scope, retry, account]);

  if (!scope[1] || account !== scope[0]) return null;
  return <>
    <Button variant="outline" size="sm" disabled={status === "loading"} onClick={() => {
      setResult({ scope, status: "loading" });
      setRetry((count) => count + 1);
    }}>{status === "loading" ? "Loading rounds…" : "Refresh rounds"}</Button>
    {status === "failed" && <p role="alert">Could not confirm the current list.</p>}
    {status === "ready" && !rows.length && <p>No delegation rounds.</p>}
    {rows.map((row) => <DelegationRoundCard key={roundKey(row)} listed sessionId={sessionId}
      identity={row} agentName={row.target_agent_name} request={row.request} />)}
  </>;
}
