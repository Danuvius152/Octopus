import { useEffect, useRef, useState } from "react";
import type { WikiJobCard, WikiJobDetail, WikiJobOutput } from "../api";
import { loadWikiJobDetail, loadWikiJobOutput, pendingWikiVersion, useWikiGeneration, useWikiJobControl, useWikiReadObservation, wikiReadGuard } from "../lib/wikiJobs";
import { useSessionStore } from "../stores/sessionStore";

export function WikiJobDetails({ card, sessionId, close, setUnavailable, check }: {
  card: WikiJobCard; sessionId: string; close: () => void; setUnavailable: () => void; check: () => void;
}) {
  // An explicit historical selection stays put; the current selection follows
  // a new attempt when a retry updates the card.
  const [selectedAttempt, setSelectedAttempt] = useState<number | null>(null);
  const attempt = selectedAttempt ?? card.attempt;
  const [detail, setDetail] = useState<WikiJobDetail | null>(null);
  const [output, setOutput] = useState<WikiJobOutput | null>(null);
  // Reading saved output cannot confirm the actions on an older detail snapshot.
  const [detailError, setDetailError] = useState("");
  const { busy: submitting, receipt, error: controlError, submit, awaitingCard, unconfirmed } =
    useWikiJobControl(sessionId, { ...card, attempt, state_version: Math.max(card.state_version, detail?.state_version ?? 0) });
  const [loadingDetails, setLoading] = useState(false);
  const [loadingOutput, setLoadingOutput] = useState(false);
  const [outputError, setOutputError] = useState("");
  const loading = loadingDetails || loadingOutput;
  const busy = loading || submitting;
  const generation = useWikiGeneration(sessionId);
  const controlsDisabled = !generation || busy || awaitingCard || !!detailError ||
    !detail || detail.state_version < card.state_version;
  const [paths, setPaths] = useState("");
  const [newPaths, setNewPaths] = useState("");
  const [refresh, setRefresh] = useState(0);
  const reading = useRef(0);
  // A discarded continuation can still prove that older actions have expired.
  const highestVersion = useRef(0);
  const controller = useRef<AbortController | null>(null);
  const outputController = useRef<AbortController | null>(null);
  const previousIdentity = useRef("");
  const token = useSessionStore((state) => state.token);
  const account = useSessionStore((state) => state.accountGeneration);
  const observation = useWikiReadObservation();
  const mainView = useSessionStore((state) => state.mainView);
  const { job_id, vault_id, state_version } = card;
  // Versions cover the job, including when selecting a different attempt.
  useEffect(() => {
    highestVersion.current = 0;
  }, [sessionId, job_id, vault_id, token, account, generation]);
  // Confirmation refreshes actions and evidence, but the selected output
  // still belongs to the same attempt. Retire it only with its observation.
  useEffect(() => {
    const request = new AbortController();
    outputController.current = request;
    setLoadingOutput(false);
    const key = JSON.stringify([sessionId, job_id, vault_id, attempt, token, account, generation]);
    if (previousIdentity.current !== key) {
      setOutput(null); setOutputError(""); setDetail(null); setDetailError("");
      previousIdentity.current = key;
    }
    return () => request.abort();
  }, [sessionId, job_id, vault_id, attempt, token, account, generation, observation]);

  useEffect(() => {
    let active = true;
    const reads = reading;
    const identity = ++reads.current;
    const request = new AbortController();
    controller.current = request;
    if (mainView !== "chat" || awaitingCard) {
      setLoading(false);
      return () => { request.abort(); reads.current++; };
    }
    const current = wikiReadGuard();
    highestVersion.current = Math.max(highestVersion.current, state_version);
    setLoading(true);
    void loadWikiJobDetail({ job_id, vault_id }, attempt, 0, request.signal).then((value) => {
      if (active && current() && reading.current === identity) {
        // Read the store again before committing, even if React has not yet
        // retired this request in response to a newer socket notification.
        if (pendingWikiVersion(sessionId, { job_id, vault_id }) > (value?.state_version ?? state_version)) return;
        if (value === null) setUnavailable();
        else if (value.state_version < highestVersion.current) {
          setDetailError("Task details are older than the last observed version. Refresh to check again.");
        } else {
          highestVersion.current = value.state_version;
          setDetail(value); setDetailError("");
        }
      }
    }).catch((failure) => { if (active && current() && reading.current === identity) setDetailError(String(failure.message)); })
      .finally(() => { if (active && current() && reading.current === identity) setLoading(false); });
    return () => { active = false; request.abort(); reads.current++; };
  }, [sessionId, job_id, vault_id, state_version, attempt, token, account, generation, observation, mainView, refresh, setUnavailable, awaitingCard]);

  const more = async () => {
    if (!detail || detail.next_offset === null || detailError || awaitingCard || busy) return;
    const identity = ++reading.current;
    const current = wikiReadGuard();
    const signal = controller.current?.signal;
    setLoading(true);
    try {
      const page = await loadWikiJobDetail(card, attempt, detail.next_offset, signal);
      if (reading.current !== identity || !current() || signal?.aborted) return;
      if (pendingWikiVersion(sessionId, card) > (page?.state_version ?? detail.state_version)) return;
      if (page === null) { setUnavailable(); return; }
      if (page.state_version === detail.state_version) {
        setDetail({ ...page, items: [...detail.items, ...page.items], outputs: [...detail.outputs, ...page.outputs] });
        return;
      }
      setDetail(null);
      highestVersion.current = Math.max(highestVersion.current, page.state_version);
      const first = await loadWikiJobDetail(card, attempt, 0, signal);
      if (reading.current !== identity || !current() || signal?.aborted) return;
      if (pendingWikiVersion(sessionId, card) > (first?.state_version ?? detail.state_version)) return;
      if (first === null) { setUnavailable(); return; }
      if (first.state_version !== highestVersion.current) {
        highestVersion.current = Math.max(highestVersion.current, first.state_version);
        setDetailError("Task details changed again. Refresh to read the latest version.");
        return;
      }
      setDetail(first);
    } catch (failure) { if (reading.current === identity && current() && !signal?.aborted) setDetailError(failure instanceof Error ? failure.message : "Could not load task details."); }
    finally { if (reading.current === identity && current() && !signal?.aborted) setLoading(false); }
  };
  const read = async (receipt: string, view: "history" | "current", more = false) => {
    const current = wikiReadGuard();
    const signal = outputController.current?.signal;
    if (!signal || signal.aborted || loadingOutput) return;
    setLoadingOutput(true); setOutputError("");
    try {
      const page = await loadWikiJobOutput(card, attempt, receipt, view, more ? output?.next_start ?? 0 : 0,
        more ? output?.revision : undefined, signal);
      if (current() && !signal.aborted) setOutput({ ...page, content: more ? (output?.content ?? "") + page.content : page.content });
    } catch (failure) { if (current() && !signal.aborted) setOutputError(failure instanceof Error ? failure.message : "Could not read output."); }
    finally { if (current() && !signal.aborted) setLoadingOutput(false); }
  };
  const act = (action: "verify" | "retry" | "readmit") => {
    const scope = action === "readmit" ? {
      paths: paths.split("\n").map((path) => path.trim()).filter(Boolean),
      ...(newPaths.trim() ? { creation: { purpose: "requested_knowledge_page" as const,
        paths: newPaths.split("\n").map((path) => path.trim()).filter(Boolean) } } : {}),
    } : {};
    void submit(action, scope);
  };
  return <section role="dialog" aria-label="Wiki task details" className="mt-2 space-y-2 rounded border border-border p-3 text-xs">
    <div className="flex justify-between gap-2"><strong>Task details</strong><button onClick={close}>Close details</button></div>
    {detail && <>
      <label>Attempt <select aria-label="Maintenance attempt" value={attempt} disabled={busy} onChange={(event) => {
        setDetail(null);
        const next = Number(event.target.value);
        setSelectedAttempt(next === card.attempt ? null : next);
      }}>{detail.attempts.map((value) => <option key={value} value={value}>{value}{value === detail.current_attempt ? " (current)" : " (historical)"}</option>)}</select></label>
      {detail.error && <pre className="whitespace-pre-wrap break-words text-destructive">{detail.error}</pre>}
      {detail.items.map((item) => <div key={item.key}><p>{item.path} · {item.status}</p>
        {item.error && <pre className="whitespace-pre-wrap break-words text-destructive">{item.error}</pre>}
        {item.execution && <details><summary>Original execution evidence</summary><pre className="overflow-auto whitespace-pre-wrap break-words">{JSON.stringify(item.execution, null, 2)}</pre></details>}
      </div>)}
      {detail.outputs.map((saved) => <div key={saved.receipt_id} className="space-y-1 border-t border-border pt-2">
        <p>{saved.path} · {saved.operation} · {saved.status}{saved.attempt === null ? " · original attempt unknown" : ""}</p>
        {saved.readback_status === "unverified" && <p>Output readback unverified</p>}
        {saved.readback_status === "unknown" && <p>Output readback requirements unknown</p>}
        <p className="whitespace-pre-wrap">{saved.reason}</p>
        {saved.current_path && <p>Current location: {saved.current_path}</p>}
        <div className="flex gap-3">
          <button disabled={loading} onClick={() => void read(saved.receipt_id, "history")} className="text-primary">Historical output</button>
          {saved.current_path && <button disabled={loading} onClick={() => void read(saved.receipt_id, "current")} className="text-primary">Open current text</button>}
        </div>
      </div>)}
      {detail.next_offset !== null && <button disabled={busy || !!detailError || awaitingCard} onClick={() => void more()} className="text-primary">More task evidence</button>}
      {detail.actions.blocked_reason && <p>{detail.actions.blocked_reason}</p>}
      {attempt === detail.current_attempt && <div className="space-y-2 border-t border-border pt-2">
        {detail.actions.verify && <div><button disabled={controlsDisabled} onClick={() => void act("verify")} className="text-primary">Verify saved result and index</button><p>Check the original evidence and rebuild indexing without running the model.</p></div>}
        {detail.actions.retry && <div><button disabled={controlsDisabled} onClick={() => void act("retry")} className="text-primary">Continue unfinished work</button><p>Start only work known to be unfinished after the original execution retired.</p></div>}
        {detail.actions.readmit && <div className="space-y-1">
          <label>Existing note paths, one per line<textarea aria-label="Existing note paths" value={paths} onChange={(event) => setPaths(event.target.value)} className="block w-full border border-border" /></label>
          <label>Original unfinished new page paths, one per line<textarea aria-label="New page paths" value={newPaths} onChange={(event) => setNewPaths(event.target.value)} className="block w-full border border-border" /></label>
          <button disabled={controlsDisabled} onClick={() => void act("readmit")} className="text-primary">Re-admit selected scope</button>
          <p>The owner explicitly grants a finite scope for the retained task. Unknown effects need verification first.</p>
        </div>}
      </div>}
    </>}
    {output && <div className="space-y-1 border-t border-border pt-2">
      <strong>{output.view === "history" ? "Historical output from this attempt" : "Current text"} · {output.path}</strong>
      <pre className="max-h-80 overflow-auto whitespace-pre-wrap break-words">{output.content}</pre>
      {output.next_start !== null && <button disabled={loading} onClick={() => void read(output.receipt_id, output.view, true)} className="text-primary">More output text</button>}
    </div>}
    {receipt && <p role="status">{receipt}</p>}
    {outputError && <p role="alert" className="whitespace-pre-wrap break-words text-destructive">{outputError}</p>}
    {awaitingCard && !submitting && <p>Current task state is unconfirmed.</p>}
    {controlError && <p role="alert" className="whitespace-pre-wrap break-words text-destructive">{controlError}</p>}
    {(unconfirmed || (awaitingCard && !submitting)) &&
      <button type="button" onClick={check} className="text-primary">Check task state</button>}
    {detailError && <><p role="alert" className="whitespace-pre-wrap break-words text-destructive">{detailError}</p>
      <button type="button" onClick={() => setRefresh((value) => value + 1)} className="text-primary">Refresh task details</button>
    </>}
  </section>;
}
