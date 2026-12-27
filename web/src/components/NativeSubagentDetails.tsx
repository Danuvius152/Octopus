import { useCallback, useContext, useEffect, useEffectEvent, useLayoutEffect, useMemo, useRef, useState } from "react";
import { TranscriptExpansion } from "./transcriptExpansion";
import { SavedHistoryContext } from "./transcriptDetails";
import { detailRows, joinDetail, liveDetailSeq, prepareDetail, type DisplayPage } from "../lib/nativeDetailRows";
import { useShallow } from "zustand/react/shallow";
import type { NativeDetailPage, RuntimeMetadata } from "../api";
import { accountFetch } from "../lib/accountFetch";
import { sessions } from "../lib/sessionList";
import { useSessionStore } from "../stores/sessionStore";
import { MessageDetails, SAVED_DETAIL_TIMEOUT_MS, SavedMessageRecord } from "./MessageDetails";
import { AcpCompactionSummary } from "./AcpCompactionSummary";
import { displayToolInput } from "../lib/messagePresentation";
import { ToolRecord } from "./ToolRecord";
import { nativeTerminalAfter, nativeWorkKey, nativeWorkRows, projectAcpSessionMessages, subagentCacheKey } from "../lib/nativeOutput";
import { bindAcpHistoryBody } from "./chatOutputVisibility";
import { normalizeMessage, type MessageInput } from "../lib/turnOutcome";
import { consistentVersionedTools, validVersionedTool, versionedToolOrigin } from "../lib/versionedTool";
import { sameAttempt } from "../lib/toolIdentity";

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

function detailPageScope(sessionId: string, anchorSeq: number | undefined, owner: string | undefined,
  requireNativeReference: boolean, refresh: number) {
  const state = useSessionStore.getState();
  return { sessionId, anchorSeq, owner, requireNativeReference, refresh,
    account: state.accountGeneration, token: state.token,
    service: state.dispatchGeneration, window: state.messageWindows[sessionId],
    latestNativeSeq: requireNativeReference ? (state.messages[sessionId] ?? []).reduce(
      (latest, row) => Math.max(latest, row.seq ?? -1), state.lastAppliedSeq[sessionId] ?? -1) : -1,
    lastSavedSeq: state.lastAppliedSeq[sessionId] ?? -1 };
}

type DetailReader = ReturnType<typeof detailPageScope> & {
  connected: boolean; connection: number; retired: boolean; generation: number;
};

function ownsReference(sessionId: string, anchorSeq: number, owner: string | undefined, state = useSessionStore.getState()) {
  const reference = nativeWorkRows(state.messages[sessionId], owner).find(row => row.seq === anchorSeq);
  const native = reference?.runtime_metadata?.native;
  const record = reference?.runtime_metadata?.record;
  const child = record?.source.kind === "acp" && record.work && !record.work.kind;
  return Boolean(reference && !reference.identity_unavailable && (native || child));
}

function ownsDetailPage(reader: DetailReader, state = useSessionStore.getState()) {
  if (state.accountGeneration !== reader.account || state.token !== reader.token ||
      state.dispatchGeneration !== reader.service || state.messageWindows[reader.sessionId] !== reader.window) return false;
  return !reader.requireNativeReference || reader.anchorSeq === undefined ||
    ownsReference(reader.sessionId, reader.anchorSeq, reader.owner, state);
}

function ownsDetailScope(reader: DetailReader, state = useSessionStore.getState()) {
  return !reader.retired && state.connected === reader.connected &&
    sessions.connectionGeneration === reader.connection && ownsDetailPage(reader, state);
}

/** A separate read view: it never merges detail pages into chat or usage. */
export function NativeSubagentDetails({ sessionId, anchorSeq: preferredAnchor, command = false, owner, requireNativeReference = false }: {
  sessionId: string;
  anchorSeq?: number;
  command?: boolean;
  owner?: string;
  requireNativeReference?: boolean;
}) {
  const view = useContext(TranscriptExpansion);
  const reuse = requireNativeReference && !command && owner && preferredAnchor !== undefined ? view?.reuse : undefined;
  const [scope, setScope] = useState(() => {
    const hit = owner && reuse?.peek(owner);
    const state = useSessionStore.getState();
    if (hit && hit.kind === "history" && hit.connection === sessions.connectionGeneration && hit.connected === state.connected &&
        ownsReference(sessionId, hit.page.anchor_seq, owner, state)) {
      return { refresh: hit.refresh, generation: 0, restored: {
        anchor: hit.page.anchor_seq, latestNativeSeq: hit.latestNativeSeq, lastSavedSeq: hit.lastSavedSeq,
      } };
    }
    return { refresh: 0, generation: 0, restored: undefined };
  });
  const [detail, setDetail] = useState<{ owner: DetailReader; page: DisplayPage | null; error: string; busy: boolean;
    verified?: boolean } | null>(null);
  const reader = detail?.owner;
  // An older page can offer another saved reference to the same collection.
  // Keep the open reader while its verified child reference is still in scope.
  const anchorSeq = preferredAnchor !== undefined && requireNativeReference && reader?.requireNativeReference &&
    reader.sessionId === sessionId && reader.owner === owner && reader.anchorSeq !== undefined &&
    reader.refresh === scope.refresh && (detail?.page || detail?.busy) && ownsDetailPage(reader)
    ? reader.anchorSeq : scope.restored?.anchor ?? (owner ? reuse?.viewing.get(owner)?.anchor : undefined) ?? preferredAnchor;
  // Keep the page's original sequence boundary while connected readers
  // change. Otherwise a live addition disappears until the next GET returns.
  const pageScope = useMemo(() => ({
    ...detailPageScope(sessionId, anchorSeq, owner, requireNativeReference, scope.refresh), ...scope.restored,
  }), [sessionId, anchorSeq, owner, requireNativeReference, scope.refresh, scope.restored]);
  const identity = useMemo(() => ({ ...pageScope, generation: scope.generation,
    connected: useSessionStore.getState().connected, connection: sessions.connectionGeneration,
    retired: false }), [pageScope, scope.generation]);
  const currentIdentity = useRef(identity);
  currentIdentity.current = identity;
  const read = useRef<{ owner: typeof identity; controller: AbortController } | null>(null);
  const currentResource = useCallback(() => currentIdentity.current === identity && ownsDetailScope(identity), [identity]);
  if (!detail && scope.restored && owner && currentResource()) {
    const hit = reuse?.peek(owner);
    if (hit?.kind === "history") setDetail({ owner: identity, page: hit.page, error: "", busy: false, verified: true });
  }
  const visible = detail?.owner === identity && currentResource() ? detail : null;
  const verified = visible?.verified ? visible.page : null;
  useLayoutEffect(() => {
    if (!reuse || !identity.owner || identity.anchorSeq === undefined || !currentResource()) return;
    reuse.bindHistory(identity.owner, identity.anchorSeq, verified);
    if (!verified) return;
    const hit = reuse.peek(identity.owner);
    if (hit?.kind === "history" && hit.page === verified) reuse.touch(identity.owner);
    else {
      const { latestNativeSeq, lastSavedSeq, refresh, connection, connected } = identity;
      reuse.remember(identity.owner, { kind: "history", page: verified, latestNativeSeq, lastSavedSeq,
        refresh, connection, connected });
    }
  }, [reuse, identity, verified, currentResource]);
  // A deferred page anchor can be outside the chat window. Its verified
  // predecessors belong to this reader, with the same cursor and budget.
  const saveContext = useCallback((body: MessageInput) => {
    const seq = body.seq;
    if (seq === undefined || !currentResource()) return;
    setDetail(previous => {
      const page = previous?.page;
      if (!page || previous.owner !== identity || !previous.verified || page.contexts?.[seq] === body ||
          !page.messages.some(row => row.seq === seq)) return previous;
      return { ...previous, page: { ...page, contexts: { ...page.contexts, [seq]: body } } };
    });
  }, [currentResource, identity]);
  // An unchanged saved reference can keep its text nodes across a connection
  // change. A retired reader never supplies controls or accepts responses.
  const retained = !visible && requireNativeReference && owner && reader?.requireNativeReference &&
    reader.owner === owner && reader.sessionId === sessionId && reader.anchorSeq === anchorSeq &&
    reader.refresh === scope.refresh && ownsDetailPage(reader) ? detail?.page : undefined;
  const page = visible?.page ?? retained ?? null;
  const savedCard = page?.child.runtime_metadata;
  const prepared = useMemo(() => prepareDetail(page), [page]);
  const { workKey, calls } = prepared;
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
  const historyInput = useMemo(() => joinDetail(prepared, live, identity, command), [prepared, live, identity, command]);
  const rows = useMemo(() => projectAcpSessionMessages(historyInput), [historyInput]);
  // Live output can still be displayed while the replacement GET is in flight.
  const shownThrough = useRef<number | undefined>(undefined);
  useLayoutEffect(() => {
    // A later result can be displayed at an earlier opener. Keep its live
    // sequence visible without moving the server's pagination cursor.
    shownThrough.current = rows.reduce((high, row) =>
      Math.max(high, row.seq ?? -1, row.tool_output_message?.seq ?? -1), -1);
  }, [rows]);
  const incompleteAcpHistory = !command && savedCard?.record?.source.kind === "acp" &&
    (partialHistory || truncated || observation?.observation_status === "closed" && page?.availability === "not_collected");
  const partialAcpHistory = incompleteAcpHistory && rows.length > 0;
  const error = visible?.error ?? "";
  const busy = visible?.busy ?? Boolean(retained);

  const retireReader = useCallback((keepPage = false) => {
    if (owner && reuse) {
      if (!keepPage || !reuse.needsReload(owner)) reuse.forget(owner);
      const intent = reuse.viewing.get(owner);
      if (intent && !keepPage) reuse.viewing.set(owner, { top: intent.top });
    }
    currentIdentity.current.retired = true;
    read.current?.controller.abort();
    setScope(({ refresh, generation, restored }) => ({ refresh: keepPage ? refresh : refresh + 1,
      generation: generation + 1, restored: keepPage ? restored : undefined }));
  }, [reuse, owner]);

  useEffect(() => {
    type State = ReturnType<typeof useSessionStore.getState>;
    const reconcile = (next: State, previous?: State) => {
      const reader = currentIdentity.current;
      const session = reader.sessionId;
      const connectionChanged = next.connected !== reader.connected || sessions.connectionGeneration !== reader.connection;
      const referenceLost = reader.requireNativeReference && (!previous ||
        next.messages[session] !== previous.messages[session] && ownsDetailPage(reader, previous)) && !ownsDetailPage(reader, next);
      if (connectionChanged || next.accountGeneration !== reader.account || next.token !== reader.token ||
          next.dispatchGeneration !== reader.service || next.messageWindows[session] !== reader.window || referenceLost) {
        // Retire synchronously, including a disconnect/reconnect in one React batch.
        retireReader(connectionChanged && reader.requireNativeReference && ownsDetailPage(reader, next));
      }
    };
    const unsubscribe = useSessionStore.subscribe(reconcile);
    // A socket can change between render and installing the listener.
    reconcile(useSessionStore.getState());
    return unsubscribe;
  }, [retireReader]);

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
    setDetail({ owner: identity, page: previous ?? null, error: "", busy: true, verified: afterSeq !== undefined });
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
        if (identity.requireNativeReference && (!Array.isArray(value.messages) ||
            value.has_more && (value.next_after_seq == null || !Number.isSafeInteger(value.next_after_seq) ||
              value.next_after_seq <= (cursor ?? -1) || value.next_after_seq !== value.messages.at(-1)?.seq) ||
            !value.messages.every((row, index, all) => row.seq != null && Number.isSafeInteger(row.seq) &&
              row.seq > (index === 0 ? cursor ?? -1 : all[index - 1].seq ?? -1)))) {
          throw new Error("Invalid saved details page.");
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
      // A retained selection is display evidence only. Replay the previously
      // read range from the new connection's cursor before publishing More.
      const bySeq = new Map(reconnect ? [] : previous?.messages.map((row) => [row.seq, row]));
      const target = identity.owner && afterSeq === undefined ? reuse?.viewing.get(identity.owner)?.through : undefined;
      const seenThrough = target ?? (rebase || reconnect ? previous.next_after_seq ?? -1 : -1);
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
    } catch (failure) {
      if (deadline?.aborted) failureMessage = "Saved detail read timed out.";
      else failureMessage = failure instanceof Error ? failure.message : "Could not load saved details.";
    } finally {
      if (current()) {
        read.current = null;
        setDetail(current => {
          const contexts = afterSeq !== undefined && current?.owner === identity && current.page?.contexts;
          return { owner: identity, page: contexts && nextPage ? { ...nextPage, contexts } : nextPage,
            error: failureMessage, busy: false, verified: !failureMessage || afterSeq !== undefined };
        });
      }
    }
  }, [sessionId, anchorSeq, identity, currentResource, command, reuse]);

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

  const start = useEffectEvent(() => {
    if (!visible?.page) void load(undefined, retained ?? undefined);
  });
  useLayoutEffect(() => () => {
    const operation = read.current;
    if (operation?.owner === identity) {
      read.current = null;
      operation.controller.abort();
    }
  }, [identity]);
  useEffect(() => {
    if (!reuse) return start();
    // A StrictMode probe can retire this mount in the same commit. Only
    // the surviving reader may start the first page or a reconnect pass.
    let mounted = true;
    queueMicrotask(() => { if (mounted) start(); });
    return () => { mounted = false; };
  }, [load, reuse]);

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
    <SavedHistoryContext.Provider value={reuse ? saveContext : undefined}>
    {rows.map((message) => <div key={JSON.stringify([sessionId, anchorSeq, scope.refresh,
      message.compactionView?.key ?? (message.tool_records ? versionedToolOrigin(message.runtime_metadata) : message.seq)])}
      className="rounded border border-gray-300 p-2">
      {message.compactionView ? <AcpCompactionSummary sessionId={sessionId} view={message.compactionView} /> :
      message.type === "tool_use" || message.type === "tool_result" ?
        <ToolRecord sessionId={sessionId} message={message} /> :
        <MessageDetails sessionId={sessionId} message={message}>{body => {
          if (body !== message && message.identity_unavailable) {
            return <SavedMessageRecord message={body} label="Full saved helper record" />;
          }
          const shown = body === message ? message : normalizeMessage(body);
          // A detail page can already contain a row when its WS event arrives.
          // Only bodies joined beyond the page cursor can be new output.
          const liveSeq = command ? undefined : liveDetailSeq(message, page);
          return <>
            <p className="font-mono text-[10px] text-gray-600">{shown.type}</p>
            {shown.tool_input && <pre className="whitespace-pre-wrap break-words">
              {JSON.stringify(displayToolInput(shown.tool_input, shown.content), null, 2)}
            </pre>}
            {shown.content != null && <pre data-helper-output-seq={liveSeq}
              ref={node => {
                if (node && liveSeq !== undefined && shown.acpMessageParts) return bindAcpHistoryBody(node, shown, historyInput);
              }}
              className="whitespace-pre-wrap break-words">{shown.content}</pre>}
          </>;
        }}</MessageDetails>}
    </div>)}
    </SavedHistoryContext.Provider>
    {visible && (command || visible.verified) && page?.has_more && page.next_after_seq !== null && <button key={identity.generation} type="button" disabled={busy}
      onClick={() => void load(page.next_after_seq!, page)}>More saved items</button>}
  </section>;
}
