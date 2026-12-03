import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { IconArrowsMaximize, IconArrowsMinimize } from "@tabler/icons-react";
import { accountFetch } from "../lib/accountFetch";
import { sessions } from "../lib/sessionList";
import type { MessageInput } from "../lib/turnOutcome";
import { savedToolRowKey } from "../lib/versionedTool";
import { useSessionStore, type ToolHistoryReadScope } from "../stores/sessionStore";

export const SAVED_DETAIL_TIMEOUT_MS = 30_000;

/** Full historical control records stay separate from current live state. */
export function SavedMessageRecord({ message, label }: { message: { seq?: number | null }; label: string }) {
  return <section aria-label={label} className="text-xs space-y-2">
    <p>{label} · sequence {message.seq}</p>
    <pre className="whitespace-pre-wrap break-words">{JSON.stringify(message, null, 2)}</pre>
  </section>;
}

export function parseSavedMessage(value: unknown, seq?: number): MessageInput {
  const row = value as Partial<MessageInput> | null;
  if (!row || row.seq !== seq || !row.role || !["user", "assistant", "system", "tool"].includes(row.role) ||
      typeof row.type !== "string") throw new Error("The saved message does not match this reference.");
  return row as MessageInput;
}

/** The mounted reader owns response validation, cancellation and scope. */
export function useSavedRead(sessionId: string, url: string | undefined, parse: (value: unknown) => MessageInput, publish = false) {
  const account = useSessionStore((state) => state.accountGeneration);
  const messageWindow = useSessionStore((state) => state.messageWindows[sessionId]);
  const connected = useSessionStore((state) => publish ? state.connected : undefined);
  const service = useSessionStore((state) => publish ? state.dispatchGeneration : undefined);
  // A disconnect and reconnect can leave the same values after a React batch.
  // Record each transition so automatic reads also start in the successor scope.
  const [connectionRevision, setConnectionRevision] = useState(0);
  const identity = useMemo(() => ({ account, sessionId, url, messageWindow, parse, connected, service, connectionRevision }),
    [account, sessionId, url, messageWindow, parse, connected, service, connectionRevision]);
  const read = useRef<{ owner: typeof identity; controller: AbortController;
    observation?: ReturnType<typeof sessions.capture>; scope?: ToolHistoryReadScope } | null>(null);
  const currentIdentity = useRef(identity);
  currentIdentity.current = identity;
  const [detail, setDetail] = useState<{ owner: typeof identity; body: MessageInput | null; error: string; busy: boolean }>(
    { owner: identity, body: null, error: "", busy: false });
  useEffect(() => {
    setDetail((previous) => previous.owner === identity ? previous : { owner: identity, body: null, error: "", busy: false });
    return () => {
      if (read.current?.owner === identity) { read.current.controller.abort(); read.current = null; }
    };
  }, [identity]);
  useEffect(() => useSessionStore.subscribe((next, previous) => {
    const operation = read.current;
    const connectionChanged = publish && (next.connected !== previous.connected || next.dispatchGeneration !== previous.dispatchGeneration ||
      !!operation?.observation && !operation.controller.signal.aborted && !sessions.current(operation.observation));
    if (operation && (next.accountGeneration !== operation.owner.account ||
        next.messageWindows[operation.owner.sessionId] !== operation.owner.messageWindow || connectionChanged)) operation.controller.abort();
    if (connectionChanged) setConnectionRevision((revision) => revision + 1);
  }), [publish]);
  const currentResource = useCallback(() => {
    const state = useSessionStore.getState();
    return currentIdentity.current === identity && state.accountGeneration === account && state.messageWindows[sessionId] === messageWindow &&
      (!publish || state.connected === connected && state.dispatchGeneration === service);
  }, [identity, account, sessionId, messageWindow, publish, connected, service]);
  const canPublish = useCallback(() => {
    const operation = read.current;
    return !!operation && operation.owner === identity && !operation.controller.signal.aborted &&
      (!operation.observation || sessions.current(operation.observation)) && currentResource();
  }, [identity, currentResource]);
  const load = useCallback(async () => {
    if (!currentResource()) return;
    read.current?.controller.abort();
    const controller = new AbortController();
    const context = useSessionStore.getState();
    const operation = { owner: identity, controller, observation: publish ? sessions.capture(context) : undefined,
      scope: publish ? { account, window: messageWindow, connected: context.connected, service: context.dispatchGeneration } : undefined };
    read.current = operation;
    const current = () => read.current === operation && canPublish();
    setDetail((previous) => ({ owner: identity, body: previous.owner === identity ? previous.body : null, error: "", busy: true }));
    let body: MessageInput | null = null;
    let error = "";
    try {
      if (!context.token || !url) {
        throw new Error("No complete saved message reference is available.");
      }
      const response = await accountFetch(url, { headers: { Authorization: `Bearer ${context.token}` },
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(SAVED_DETAIL_TIMEOUT_MS)]), cache: "no-store" });
      if (!response.ok) throw new Error(`Could not load full message (HTTP ${response.status}).`);
      const payload = await response.json();
      if (!current()) return;
      body = parse(payload);
    } catch (failure) {
      error = failure instanceof Error ? failure.message : "Could not load full message.";
    } finally {
      if (current()) setDetail((previous) => ({ owner: identity,
        body: body ?? (previous.owner === identity ? previous.body : null), error, busy: false }));
    }
  }, [currentResource, identity, url, parse, publish, canPublish, account, messageWindow]);
  const publicationScope = useCallback((): ToolHistoryReadScope | undefined =>
    canPublish() ? read.current?.scope : undefined, [canPublish]);
  return { body: detail.owner === identity ? detail.body : null,
    error: detail.owner === identity ? detail.error : "", busy: detail.owner === identity && detail.busy, load, publicationScope };
}

/** Only the mounted message view owns a full saved body. */
export function useMessageDetail(sessionId: string, detailRef?: string | null, seq?: number, toolKey?: string) {
  const expected = `/api/sessions/${encodeURIComponent(sessionId)}/messages/${seq}`;
  const parse = useCallback((value: unknown) => {
    const body = parseSavedMessage(value, seq);
    if (toolKey !== undefined && toolKey !== savedToolRowKey(body)) {
      throw new Error("The saved message does not match this call.");
    }
    return body;
  }, [seq, toolKey]);
  return useSavedRead(sessionId, seq !== undefined && detailRef === expected ? `${expected}?view=browser` : undefined, parse);
}

interface SavedMessageReference {
  seq?: number | null; body_state?: "inline" | "preview"; detail_ref?: string | null; identity_unavailable?: boolean;
}

export function MessageDetails<T extends SavedMessageReference>({ sessionId, message, children, expandWithMessage = false, onBody, toolRecord }: {
  sessionId: string; message: T; expandWithMessage?: boolean; toolRecord?: MessageInput;
  onBody?: (body: MessageInput | null) => void;
  children: (message: T | MessageInput, loadDetail?: () => void) => ReactNode;
}) {
  const detail = useMessageDetail(sessionId, message.detail_ref, message.seq ?? undefined, toolRecord && savedToolRowKey(toolRecord));
  const [expanded, setExpanded] = useState(true);
  const preview = message.body_state === "preview";
  const displayed = preview && expanded ? detail.body : null;
  useEffect(() => {
    onBody?.(displayed);
    return () => { if (displayed) onBody?.(null); };
  }, [onBody, displayed]);
  const load = () => {
    setExpanded(true);
    if (!detail.body && !detail.busy) void detail.load();
  };
  const action = displayed ? "Show preview" : "View full message";
  return <div className={preview ? `relative group/message${expandWithMessage ? "" : " min-h-12 pr-10"}` : undefined}>
    {children(displayed || message, preview && expandWithMessage ? load : undefined)}
    {preview && !expandWithMessage && <button type="button" aria-label={action} title={action} aria-expanded={Boolean(displayed)}
      className="absolute top-6 right-2 rounded p-1 text-muted-foreground bg-card shadow-sm opacity-0 group-hover/message:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100 hover:text-foreground"
      disabled={detail.busy} onClick={() => { if (displayed) setExpanded(false); else load(); }}>
      {displayed ? <IconArrowsMinimize size={14} /> : <IconArrowsMaximize size={14} />}
    </button>}
    {preview && (detail.busy || detail.error) && <div className="text-xs text-muted-foreground space-y-1">
      {detail.busy && <p role="status">Loading full message…</p>}
      {detail.error && <><p role="alert">{detail.error}</p>
        <button type="button" className="underline" disabled={detail.busy} aria-expanded={Boolean(displayed)} onClick={load}>Retry full message</button></>}
    </div>}
  </div>;
}
