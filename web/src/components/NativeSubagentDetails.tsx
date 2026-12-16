import { useCallback, useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useShallow } from "zustand/react/shallow";
import type { NativeDetailPage, RuntimeMetadata } from "../api";
import { accountFetch } from "../lib/accountFetch";
import { useSessionStore } from "../stores/sessionStore";
import { MessageDetails, SAVED_DETAIL_TIMEOUT_MS, SavedMessageRecord } from "./MessageDetails";
import { AcpCompactionSummary } from "./AcpCompactionSummary";
import { displayToolInput } from "../lib/messagePresentation";
import { ToolInputDetails } from "./ToolInputDetails";
import { acpSessionPatch, nativeTerminalAfter, nativeWorkKey, nativeWorkRows, projectAcpSessionMessages, subagentCacheKey } from "../lib/nativeOutput";
import { normalizeMessage } from "../lib/turnOutcome";
import { consistentVersionedTools, mergeSavedToolRows, projectVersionedToolRows, validVersionedTool, versionedToolOrigin, withFullToolRecord } from "../lib/versionedTool";
import { acpToolKind, collaborationLabel, foldedSuccess, pendingToolName, toolResultPresentation, usesSavedAcpOutput } from "./toolResultPresentation";
import { ToolResultBlock } from "./ToolResultBlock";
import { SavedToolUpdates } from "./SavedToolUpdates";
import { sameAttempt } from "../lib/toolIdentity";

const detailTypes = new Set(["text", "thinking", "tool_use", "tool_result", "tool_patch", "native_compaction"]);

function commandAuditSource(row: RuntimeMetadata | null | undefined, card: RuntimeMetadata): boolean {
  const source = row?.record?.source;
  const subject = card.record?.source;
  return Boolean(row?.tool_call_id && sameAttempt(row, card) && source?.kind === "acp" && subject?.kind === "acp" &&
    source.session_id === subject.session_id && source.root_session_id === subject.root_session_id &&
    (source.input_group_id ?? null) === (subject.input_group_id ?? null) &&
    (source.connection_generation ?? null) === (subject.connection_generation ?? null) &&
    (source.child_work_segment ?? null) === (subject.child_work_segment ?? null) &&
    (row?.record?.work?.card_id ?? null) === (card.record?.work?.parent_card_id ?? null));
}

function detailRows(page: NativeDetailPage["messages"]) {
  return page.map((row) => ({
    ...row, seq: row.seq ?? undefined, created_at: row.created_at ?? undefined,
    session_id: row.session_id ?? undefined, tool_input: row.tool_input ?? undefined, tool_name: row.tool_name ?? undefined,
    tool_use_id: row.tool_use_id ?? undefined, is_error: row.is_error ?? undefined, cost: row.cost ?? undefined,
  }));
}

function detailPageScope(sessionId: string, anchorSeq: number | undefined, owner: string | undefined,
  requireNativeReference: boolean, refresh: number) {
  const state = useSessionStore.getState();
  return { sessionId, anchorSeq, owner, requireNativeReference, refresh,
    account: state.accountGeneration,
    service: state.dispatchGeneration, window: state.messageWindows[sessionId],
    latestNativeSeq: requireNativeReference ? (state.messages[sessionId] ?? []).reduce(
      (latest, row) => Math.max(latest, row.seq ?? -1), state.lastAppliedSeq[sessionId] ?? -1) : -1,
    lastSavedSeq: state.lastAppliedSeq[sessionId] ?? -1 };
}

type DetailReader = ReturnType<typeof detailPageScope> & { connected: boolean; retired: boolean; generation: number };
// Only the server's next_after_seq advances pagination. A shorter reconnect
// page can still have previously visible live rows past that cursor.
type DisplayPage = NativeDetailPage & { shownThrough?: number };

function ownsDetailPage(reader: DetailReader, state = useSessionStore.getState()) {
  if (state.accountGeneration !== reader.account ||
      state.dispatchGeneration !== reader.service || state.messageWindows[reader.sessionId] !== reader.window) return false;
  if (!reader.requireNativeReference || reader.anchorSeq === undefined) return true;
  const reference = state.messages[reader.sessionId]?.find((row) => row.seq === reader.anchorSeq);
  const native = reference?.runtime_metadata?.native;
  const record = reference?.runtime_metadata?.record;
  const child = record?.source.kind === "acp" && record.work && !record.work.kind;
  return Boolean(reader.owner && reference && !reference.identity_unavailable && (native || child) &&
    nativeWorkKey(reference.runtime_metadata, native?.thread_id, native?.turn_id) === reader.owner);
}

function ownsDetailScope(reader: DetailReader, state = useSessionStore.getState()) {
  return !reader.retired && state.connected === reader.connected && ownsDetailPage(reader, state);
}

/** A separate read view: it never merges detail pages into chat or usage. */
export function NativeSubagentDetails({ sessionId, anchorSeq: preferredAnchor, command = false, owner, requireNativeReference = false }: {
  sessionId: string;
  anchorSeq?: number;
  command?: boolean;
  owner?: string;
  requireNativeReference?: boolean;
}) {
  const [scope, setScope] = useState({ refresh: 0, generation: 0 });
  const [detail, setDetail] = useState<{ owner: DetailReader; page: DisplayPage | null; error: string; busy: boolean } | null>(null);
  const reader = detail?.owner;
  // An older page can offer another saved reference to the same collection.
  // Keep the open reader while its verified child reference is still in scope.
  const anchorSeq = preferredAnchor !== undefined && requireNativeReference && reader?.requireNativeReference &&
    reader.sessionId === sessionId && reader.owner === owner && reader.anchorSeq !== undefined &&
    reader.refresh === scope.refresh && (detail?.page || detail?.busy) && ownsDetailPage(reader)
    ? reader.anchorSeq : preferredAnchor;
  // Keep the page's original sequence boundary while connected readers
  // change. Otherwise a live addition disappears until the next GET returns.
  const pageScope = useMemo(() => detailPageScope(sessionId, anchorSeq, owner, requireNativeReference, scope.refresh),
    [sessionId, anchorSeq, owner, requireNativeReference, scope.refresh]);
  const identity = useMemo(() => ({ ...pageScope, generation: scope.generation,
    connected: useSessionStore.getState().connected, retired: false }), [pageScope, scope.generation]);
  const currentIdentity = useRef(identity);
  currentIdentity.current = identity;
  const read = useRef<{ owner: typeof identity; controller: AbortController } | null>(null);
  const currentResource = useCallback(() => currentIdentity.current === identity && ownsDetailScope(identity), [identity]);
  const visible = detail?.owner === identity && currentResource() ? detail : null;
  // An unchanged saved reference can keep its text nodes across a connection
  // change. A retired reader never supplies controls or accepts responses.
  const retained = !visible && requireNativeReference && owner && reader?.requireNativeReference &&
    reader.owner === owner && reader.sessionId === sessionId && reader.anchorSeq === anchorSeq &&
    reader.refresh === scope.refresh && ownsDetailPage(reader) ? detail?.page : undefined;
  const page = visible?.page ?? retained ?? null;
  const savedCard = page?.child.runtime_metadata;
  const workKey = nativeWorkKey(savedCard, page?.child.native_thread_id, page?.child.native_turn_id);
  const saved = useMemo(() => page ? detailRows(page.messages).map(normalizeMessage) : [], [page]);
  const calls = useMemo(() => new Set(saved.filter((row) =>
    row.type === "tool_use" || row.type === "tool_result" || row.type === "tool_patch")
    .map((row) => versionedToolOrigin(row.runtime_metadata)).filter((call) => call !== undefined)), [saved]);
  const live = useSessionStore(useShallow((state) => {
    const messages = state.messages[sessionId];
    if (!command || !workKey) return nativeWorkRows(messages, workKey);
    // Command status belongs to the work, audit rows to its verified calls.
    return messages?.filter((row) => row.type === "native_subagent"
      ? nativeWorkKey(row.runtime_metadata) === workKey : calls.has(versionedToolOrigin(row.runtime_metadata)!)) ?? [];
  }));
  const cacheKey = page && savedCard?.native ? subagentCacheKey(page.child) : workKey;
  const cached = useSessionStore((state) => cacheKey ? state.subagents[sessionId]?.[cacheKey] : undefined);
  const liveCard = cached?.runtime_metadata;
  const savedObservation = savedCard?.record?.observation;
  const liveObservation = workKey !== undefined && nativeWorkKey(liveCard) === workKey
    ? liveCard?.record?.observation : undefined;
  // The detail snapshot may have committed before its corresponding WS event.
  // Closing the same work advances the collection phase even without a new page.
  const observation = savedObservation?.observation_status === "open" && liveObservation?.observation_status === "closed"
    ? liveObservation : savedObservation ?? liveObservation;
  const truncated = savedObservation?.truncated === true || liveObservation?.truncated === true;
  const partialHistory = observation?.observation_status === "closed" && observation.coverage === "partial";
  const terminal = page && requireNativeReference
    ? nativeTerminalAfter(live, page.child, identity.latestNativeSeq, cached) : undefined;
  const status = observation?.status ?? terminal?.status ?? page?.child.status;
  const stopReason = observation ? observation.stop_reason : terminal ? terminal.stop_reason : page?.child.stop_reason;
  const rows = useMemo(() => {
    if (!page) return [];
    const card = page.child.runtime_metadata;
    if (!card?.record?.work) {
      if (!identity.requireNativeReference || !workKey) return projectAcpSessionMessages(saved);
      // History prepends cannot fill gaps in a detail page. Only append
      // later collected items of this exact turn beyond both read cursors.
      const through = Math.max(identity.latestNativeSeq, page.next_after_seq ?? -1, saved.at(-1)?.seq ?? -1);
      const appended = live.filter(row => detailTypes.has(row.type) && row.seq !== undefined && row.seq > through &&
        (!page.has_more || row.seq <= (page.shownThrough ?? -1)));
      return projectAcpSessionMessages([...saved, ...appended]);
    }
    const work = nativeWorkKey(card);
    const known = live.filter((row) => detailTypes.has(row.type) && row.seq !== undefined &&
      (command ? calls.has(versionedToolOrigin(row.runtime_metadata)!) :
        nativeWorkKey(row.runtime_metadata) === work));
    const sequences = new Set(saved.map((row) => row.seq));
    // An unread saved page may contain a newer replacement of this message.
    const updates = known.filter((row) => !sequences.has(row.seq) &&
      !(page.has_more && (acpSessionPatch(row)?.mode === "append" || row.compaction?.mode === "append")) &&
      (row.seq! > identity.lastSavedSeq || row.seq! > (page.next_after_seq ?? -1) &&
        (row.type === "tool_result" || row.type === "tool_patch") && calls.has(versionedToolOrigin(row.runtime_metadata)!)));
    const merged = [...mergeSavedToolRows(known, saved).map(normalizeMessage), ...updates]
      .sort((a, b) => (a.seq ?? -1) - (b.seq ?? -1));
    return projectAcpSessionMessages(projectVersionedToolRows(consistentVersionedTools(merged) ? merged : saved));
  }, [page, live, identity, command, saved, calls, workKey]);
  // Live output can still be displayed while the replacement GET is in flight.
  const shownThrough = useRef<number | undefined>(undefined);
  useLayoutEffect(() => { shownThrough.current = rows.at(-1)?.seq; }, [rows]);
  const incompleteAcpHistory = !command && savedCard?.record?.source.kind === "acp" &&
    (partialHistory || truncated || observation?.observation_status === "closed" && page?.availability === "not_collected");
  const partialAcpHistory = incompleteAcpHistory && rows.length > 0;
  const error = visible?.error ?? "";
  const busy = visible?.busy ?? Boolean(retained);

  const retireReader = useCallback((keepPage = false) => {
    currentIdentity.current.retired = true;
    read.current?.controller.abort();
    setScope(({ refresh, generation }) => ({ refresh: keepPage ? refresh : refresh + 1, generation: generation + 1 }));
  }, []);

  useEffect(() => useSessionStore.subscribe((next, previous) => {
    const reader = currentIdentity.current;
    const session = reader.sessionId;
    const referenceLost = reader.requireNativeReference && next.messages[session] !== previous.messages[session] &&
      ownsDetailPage(reader, previous) && !ownsDetailPage(reader, next);
    if (next.connected !== previous.connected || next.accountGeneration !== previous.accountGeneration ||
        next.dispatchGeneration !== previous.dispatchGeneration || next.messageWindows[session] !== previous.messageWindows[session] ||
        referenceLost) {
      // Retire on publication so a later snapshot or reconnect in the same
      // React batch cannot reactivate the old reader.
      retireReader(next.connected !== previous.connected && reader.requireNativeReference && ownsDetailPage(reader, next));
    }
  }), [retireReader]);

  const load = useCallback(async (afterSeq?: number, previous?: DisplayPage) => {
    if (!currentResource()) return;
    const context = useSessionStore.getState();
    if (anchorSeq === undefined || !context.token) {
      setDetail({ owner: identity, page: null, error: "", busy: false });
      return;
    }
    read.current?.controller.abort();
    const controller = new AbortController();
    const operation = { owner: identity, controller };
    read.current = operation;
    const current = () => read.current === operation && !controller.signal.aborted && currentResource();
    setDetail({ owner: identity, page: previous ?? null, error: "", busy: true });
    let deadline: AbortSignal | undefined;
    let nextPage = previous ?? null;
    let failureMessage = "";
    const rebase = command && afterSeq === undefined && previous !== undefined;
    try {
      deadline = AbortSignal.timeout(SAVED_DETAIL_TIMEOUT_MS);
      const signal = AbortSignal.any([controller.signal, deadline]);
      const loadPage = async (cursor: number | undefined, cutoff: number | null | undefined) => {
        if (!current()) return;
        const query = new URLSearchParams({ view: "browser" });
        if (cursor !== undefined) {
          query.set("after_seq", String(cursor));
          if (command && cutoff != null) query.set("audit_through_seq", String(cutoff));
        }
        const response = await accountFetch(`/api/sessions/${encodeURIComponent(sessionId)}/native-details/${anchorSeq}?${query}`, {
          headers: { Authorization: `Bearer ${context.token}` }, signal,
        });
        if (!current()) return;
        if (!response.ok) {
          void response.body?.cancel().catch(() => {});
          throw new Error(`Could not load saved details (HTTP ${response.status}).`);
        }
        const value: NativeDetailPage = await response.json();
        if (!current()) return;
        if (value.anchor_seq !== anchorSeq) throw new Error("Details belong to a different task.");
        const metadata = value.child?.runtime_metadata;
        const work = nativeWorkKey(metadata, value.child?.native_thread_id, value.child?.native_turn_id);
        if (command ? metadata?.record?.work?.kind !== "command" || work !== identity.owner :
            identity.owner && work !== identity.owner) {
          throw new Error(command ? "Details belong to a different command." : "Details belong to a different task.");
        }
        if (command && (value.audit_through_seq == null || !Number.isSafeInteger(value.audit_through_seq) ||
            (cutoff != null && value.audit_through_seq !== cutoff) ||
            (value.has_more && (value.next_after_seq == null || value.next_after_seq <= (cursor ?? -1))))) {
          throw new Error("Invalid saved command cursor.");
        }
        if (metadata?.record?.work) {
          const parent = previous?.child.runtime_metadata;
          if (!work || (parent && nativeWorkKey(parent) !== work) || !Array.isArray(value.messages) ||
              !detailRows(value.messages).every((row, index, all) => row.seq !== undefined &&
                row.seq > (index === 0 ? cursor ?? -1 : all[index - 1].seq ?? -1) &&
                ((command ? commandAuditSource(row.runtime_metadata, metadata) :
                  nativeWorkKey(row.runtime_metadata) === work) ||
                  ("identity_unavailable" in row && row.identity_unavailable === true)) && validVersionedTool(row))) {
            throw new Error("Invalid saved details page.");
          }
        }
        return value;
      };
      let value = await loadPage(afterSeq, rebase ? undefined : previous?.audit_through_seq);
      if (!value) return;
      const reconnect = !command && afterSeq === undefined && previous !== undefined;
      const bySeq = new Map(previous?.messages.map((row) => [row.seq, row]));
      const seenThrough = rebase ? previous?.next_after_seq ?? -1 : -1;
      while (true) {
        for (const row of value.messages) if (reconnect || !bySeq.has(row.seq)) bySeq.set(row.seq, row);
        const cursor = value.next_after_seq;
        if (!value.has_more || cursor == null || cursor >= seenThrough) break;
        const more = await loadPage(cursor, value.audit_through_seq);
        if (!more) return;
        value = more;
      }
      const messages = [...bySeq.values()].sort((a, b) => (a.seq ?? -1) - (b.seq ?? -1));
      if (value.child?.runtime_metadata?.record?.work && !consistentVersionedTools(detailRows(messages))) {
        throw new Error("Invalid saved tool history.");
      }
      nextPage = { ...value, messages };
      if (value.has_more && identity.requireNativeReference) {
        nextPage.shownThrough = reconnect && !previous.has_more ? shownThrough.current : previous?.shownThrough;
      }
      if (reconnect && value.has_more && (previous.next_after_seq ?? -1) > (value.next_after_seq ?? -1)) {
        nextPage.next_after_seq = previous.next_after_seq;
      }
    } catch (failure) {
      if (deadline?.aborted) failureMessage = "Saved detail read timed out.";
      else failureMessage = failure instanceof Error ? failure.message : "Could not load saved details.";
    } finally {
      if (current()) {
        read.current = null;
        setDetail({ owner: identity, page: nextPage, error: failureMessage, busy: false });
      }
    }
  }, [sessionId, anchorSeq, identity, currentResource, command]);

  const attemptedAudit = useRef<{ owner: typeof identity; seq: number } | null>(null);
  useEffect(() => {
    if (!command || !page || page.audit_through_seq == null || busy) return;
    const cutoff = page.audit_through_seq;
    const newAudit = live.reduce((latest, row) =>
      row.type === "native_subagent" && nativeWorkKey(row.runtime_metadata) === workKey &&
      row.runtime_metadata?.record?.observation?.audit_tool_call_id != null
        ? Math.max(latest, row.seq ?? -1) : latest, cutoff);
    if (newAudit <= cutoff || (attemptedAudit.current?.owner === identity && attemptedAudit.current.seq >= newAudit)) return;
    attemptedAudit.current = { owner: identity, seq: newAudit };
    void load(undefined, page);
  }, [busy, command, identity, live, load, page, workKey]);

  const initialPage = useEffectEvent(() => retained ?? undefined);
  useEffect(() => {
    void load(undefined, initialPage());
    return () => {
      const operation = read.current;
      if (operation?.owner === identity) {
        read.current = null;
        operation.controller.abort();
      }
    };
  }, [load, identity]);

  const label = command ? "Saved command calls" : "Saved helper details";
  return <section aria-label={label} className="space-y-2 border-t border-gray-300 pt-2 text-xs">
    <div className="flex items-center justify-between gap-2">
      <strong>{label}</strong>
      <button key={identity.generation} type="button" onClick={() => {
        if (!currentResource()) return;
        if (command && page) void load(undefined, page);
        else retireReader();
      }}>Refresh details</button>
    </div>
    {anchorSeq === undefined && <p>No saved reference is available for this {command ? "command" : "helper"} yet.</p>}
    {busy && <p role="status">Loading saved details…</p>}
    {error && <p role="alert" className="text-destructive">{error} Refresh to try again.</p>}
    {(truncated || partialAcpHistory) && <p>
      {truncated ? (command ? "Command history was truncated." : "Helper history was truncated.") : "Only part of this helper’s history was collected."}
      {partialAcpHistory ? " Showing saved ACP records. Local transcript supplement is unavailable."
        : " Only collected items are shown."}
    </p>}
    {!truncated && page?.availability === "not_collected" && !rows.length && <p>
      {command ? "No saved command calls were collected." : "Helper history was not collected. Viewing it cannot recover missing content."}
    </p>}
    {incompleteAcpHistory && rows.length === 0 && <p>Local transcript supplement is unavailable.</p>}
    {page && !command && <p>Observed helper state: {status}{stopReason ? ` (${stopReason})` : ""}</p>}
    {page && !command && <p>Detail coverage: {truncated ? "truncated" : partialHistory ? "partial" :
      observation?.coverage ?? (page.availability === "not_collected" && !rows.length ? "not collected" : "saved records")}</p>}
    {page && !command && <p className="text-gray-700">Helper completion does not confirm that its parent has consumed the result.</p>}
    {rows.map((message) => <div key={JSON.stringify([sessionId, anchorSeq, scope.refresh,
      message.compactionView?.key ?? (message.tool_records ? versionedToolOrigin(message.runtime_metadata) : message.seq)])}
      className="rounded border border-gray-300 p-2">
      {message.compactionView ? <AcpCompactionSummary sessionId={sessionId} view={message.compactionView} /> :
      <SavedToolUpdates sessionId={sessionId} message={message}>{(projected, updates) =>
        <MessageDetails sessionId={sessionId} message={projected}
          toolRecord={projected.tool_records?.find((row) => row.seq === projected.seq)}>{(body) => {
          if (body !== projected && projected.identity_unavailable) {
            return <SavedMessageRecord message={body} label="Full saved helper record" />;
          }
          const shown = body === projected ? projected : withFullToolRecord(projected, normalizeMessage(body));
          const result = shown.tool_output_message ?? (shown.type === "tool_result" && usesSavedAcpOutput(shown) ? shown : undefined);
          return <>
            <p className="font-mono text-[10px] text-gray-600">
              {[collaborationLabel(shown), shown.type, shown.tool_name, shown.is_error && "failed"].filter(Boolean).join(" · ")}
            </p>
            {shown.type === "tool_use" ? <ToolInputDetails message={shown} /> : shown.tool_input &&
              <pre className="whitespace-pre-wrap break-words">{JSON.stringify(displayToolInput(shown.tool_input, shown.content), null, 2)}</pre>}
            {shown.tool_content !== undefined && !shown.tool_output_capture && !(result && usesSavedAcpOutput(result)) &&
              <pre className="whitespace-pre-wrap break-words">{JSON.stringify(shown.tool_content, null, 2)}</pre>}
            {result ? <MessageDetails sessionId={sessionId} message={result} toolRecord={result}>
              {(full) => {
                const call = full === result ? shown : withFullToolRecord(shown, normalizeMessage(full));
                const output = call.tool_output_message ?? call;
                if (foldedSuccess(output)) return <details>
                  <summary>Completed</summary>{toolResultPresentation(output).detail()}
                </details>;
                if (usesSavedAcpOutput(output) && (acpToolKind(output) || pendingToolName(output) ||
                    call.type === "tool_result" || call.tool_context_reference)) {
                  return <ToolResultBlock sessionId={sessionId} call={call} message={output} />;
                }
                const presentation = toolResultPresentation(output);
                return <>
                  {presentation.outcome && <p className="text-destructive">{presentation.outcome}</p>}
                  <pre className="whitespace-pre-wrap break-words">{presentation.detail()}</pre>
                </>;
              }}
            </MessageDetails> : shown.tool_output_capture ?
              <pre className="whitespace-pre-wrap break-words">{toolResultPresentation(shown).detail()}</pre> :
              "tool_raw_output" in shown && shown.tool_raw_output !== null ?
              <pre className="whitespace-pre-wrap break-words">{JSON.stringify(shown.tool_raw_output, null, 2)}</pre> :
              shown.content !== null && shown.content !== undefined && <pre className="whitespace-pre-wrap break-words">{shown.content}</pre>}
            {updates}
          </>;
        }}</MessageDetails>}
      </SavedToolUpdates>}
    </div>)}
    {visible && page?.has_more && page.next_after_seq !== null && <button key={identity.generation} type="button" disabled={busy}
      onClick={() => void load(page.next_after_seq!, page)}>More saved items</button>}
  </section>;
}
