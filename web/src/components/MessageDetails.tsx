import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { IconArrowsMaximize, IconArrowsMinimize } from "@tabler/icons-react";
import { shallow } from "zustand/shallow";
import { accountFetch } from "../lib/accountFetch";
import { acpMessagePartKey, foldAcpMessage } from "../lib/nativeOutput";
import { isSelectedChat, sessions } from "../lib/sessionList";
import { rootSourceMatches } from "../lib/rootText";
import { normalizeMessage, type MessageInput } from "../lib/turnOutcome";
import { toolDetailKey, toolFields, type TranscriptDetails } from "./transcriptDetails";
import type { StepReader } from "./transcriptExpansion";
import { savedToolRowKey } from "../lib/versionedTool";
import { toolReadKey } from "../lib/toolIdentity";
import { useSessionStore, type Message, type ToolHistoryReadScope } from "../stores/sessionStore";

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

const noSavedReadSubscription = () => () => {};

type SavedGet = (url: string | undefined) => Promise<unknown>;
type ReadOptions = { publish?: boolean; enabled?: boolean; restartOnReconnect?: boolean; selectedOnly?: boolean };

export function useSavedRead(sessionId: string, url: string | undefined, parse: (value: unknown) => MessageInput,
  options: ReadOptions = {}) {
  const read = useCallback(async (get: SavedGet) => parse(await get(url)), [url, parse]);
  return useSavedResource(sessionId, read, options);
}

/** One mounted resource owns all its GETs and publishes only a complete result. */
function useSavedResource<T>(sessionId: string, resolve: (get: SavedGet) => Promise<T>,
  { publish = false, enabled = true, restartOnReconnect = false, selectedOnly = false, resourceKey, lifetime }: ReadOptions & {
    resourceKey?: string; lifetime?: object;
  }) {
  // An old subscription can still read during the successor's first commit.
  // Share snapshots only within the same selector.
  const getScope = useMemo(() => {
    if (!enabled) return () => undefined;
    const readScope = () => {
      const state = useSessionStore.getState();
      return {
        account: state.accountGeneration,
        messageWindow: state.messageWindows[sessionId],
        connected: publish ? state.connected : undefined,
        service: publish ? state.dispatchGeneration : undefined,
      };
    };
    let snapshot: ReturnType<typeof readScope> | undefined;
    return () => {
      const next = readScope();
      if (!snapshot || !shallow(snapshot, next)) snapshot = next;
      return snapshot;
    };
  }, [enabled, sessionId, publish]);
  const scope = useSyncExternalStore(enabled ? useSessionStore.subscribe : noSavedReadSubscription, getScope);
  // A disconnect and reconnect can leave the same values after a React batch.
  // Record each transition so automatic reads also start in the successor scope.
  const [connectionRevision, setConnectionRevision] = useState(0);
  const resource = resourceKey ?? resolve;
  const identity = useMemo(() => ({ scope, sessionId, resource, connectionRevision, lifetime }),
    [scope, sessionId, resource, connectionRevision, lifetime]);
  const read = useRef<{ owner: typeof identity; controller: AbortController;
    observation?: ReturnType<typeof sessions.capture>; scope?: ToolHistoryReadScope } | null>(null);
  const currentIdentity = useRef(identity);
  currentIdentity.current = identity;
  const [detail, setDetail] = useState<{ owner: typeof identity; body: T | null; error: string; busy: boolean }>(
    { owner: identity, body: null, error: "", busy: false });
  useLayoutEffect(() => {
    setDetail((previous) => previous.owner === identity ? previous : { owner: identity, body: null, error: "", busy: false });
    return () => {
      if (read.current?.owner === identity) { read.current.controller.abort(); read.current = null; }
    };
  }, [identity]);
  useEffect(() => {
    if (!enabled || !publish) return;
    return useSessionStore.subscribe((next, previous) => {
      const operation = read.current;
      const connectionChanged = next.connected !== previous.connected || next.dispatchGeneration !== previous.dispatchGeneration ||
        !!operation?.observation && !operation.controller.signal.aborted && !sessions.current(operation.observation);
      if (operation && (next.accountGeneration !== operation.owner.scope?.account ||
          next.messageWindows[operation.owner.sessionId] !== operation.owner.scope?.messageWindow || connectionChanged)) operation.controller.abort();
      if (connectionChanged) setConnectionRevision((revision) => revision + 1);
    });
  }, [enabled, publish]);
  const currentResource = useCallback(() => {
    if (!scope || currentIdentity.current !== identity) return false;
    const state = useSessionStore.getState();
    return state.accountGeneration === scope.account && state.messageWindows[sessionId] === scope.messageWindow &&
      (!publish || state.connected === scope.connected && state.dispatchGeneration === scope.service);
  }, [identity, scope, sessionId, publish]);
  const canPublish = useCallback(() => {
    const operation = read.current;
    return !!operation && operation.owner === identity && !operation.controller.signal.aborted &&
      (!operation.observation || sessions.current(operation.observation)) && currentResource();
  }, [identity, currentResource]);
  const load = useCallback(async () => {
    if (!scope || !currentResource()) return;
    read.current?.controller.abort();
    const controller = new AbortController();
    const context = useSessionStore.getState();
    const operation = { owner: identity, controller, observation: publish || restartOnReconnect ? sessions.capture(context) : undefined,
      scope: publish ? { account: scope.account, window: scope.messageWindow, connected: context.connected, service: context.dispatchGeneration } : undefined };
    read.current = operation;
    // A newly shown control can start reading before its reader's effects run.
    const unsubscribe = publish ? undefined : useSessionStore.subscribe((state) => {
      if (state.accountGeneration !== scope.account || state.messageWindows[sessionId] !== scope.messageWindow) controller.abort();
      // A manual tool read belongs to its connection only while in flight.
      // Keep a verified body for the lifetime of this row in the same view.
      else if ((selectedOnly && !isSelectedChat(sessionId, state)) ||
          (operation.observation && (state.connected !== context.connected || !sessions.current(operation.observation)))) {
        controller.abort();
        setConnectionRevision(revision => revision + 1);
      }
    });
    if (unsubscribe) controller.signal.addEventListener("abort", unsubscribe, { once: true });
    const current = () => read.current === operation && canPublish();
    setDetail((previous) => ({ owner: identity, body: previous.owner === identity ? previous.body : null, error: "", busy: true }));
    let body: T | null = null;
    let error = "";
    try {
      body = await resolve(async (url) => {
        if (!context.token || !url) throw new Error("No complete saved message reference is available.");
        if (!current()) throw new Error("The saved message is no longer current.");
        const response = await accountFetch(url, { headers: { Authorization: `Bearer ${context.token}` },
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(SAVED_DETAIL_TIMEOUT_MS)]), cache: "no-store" });
        if (!response.ok) throw new Error(`Could not load full message (HTTP ${response.status}).`);
        const payload: unknown = await response.json();
        if (!current()) throw new Error("The saved message is no longer current.");
        return payload;
      });
    } catch (failure) {
      error = failure instanceof Error ? failure.message : "Could not load full message.";
    } finally {
      if (unsubscribe && !controller.signal.aborted) {
        controller.signal.removeEventListener("abort", unsubscribe);
        unsubscribe();
      }
      if (current()) setDetail((previous) => ({ owner: identity,
        body: body ?? (previous.owner === identity ? previous.body : null), error, busy: false }));
    }
  }, [currentResource, identity, resolve, publish, canPublish, scope, sessionId, restartOnReconnect, selectedOnly]);
  const publicationScope = useCallback((): ToolHistoryReadScope | undefined =>
    canPublish() ? read.current?.scope : undefined, [canPublish]);
  return { body: detail.owner === identity ? detail.body : null,
    error: detail.owner === identity ? detail.error : "", busy: detail.owner === identity && detail.busy, load, publicationScope };
}

export function messageUrl(sessionId: string, seq?: number, ref?: string | null) {
  const expected = `/api/sessions/${encodeURIComponent(sessionId)}/messages/${seq}`;
  return seq !== undefined && Number.isSafeInteger(seq) && seq >= 0 && ref === expected ? `${expected}?view=browser` : undefined;
}

/** A reference and a richer preview can describe the same whole-row GET. */
export function useToolRowDetail(sessionId: string, row?: Message, reuse?: TranscriptDetails) {
  const key = row && (reuse ? toolReadKey(row) : savedToolRowKey(row));
  const fields = row ? toolFields(row) : [];
  const reference = reuse && row && toolDetailKey(row);
  const detail = useSavedResource(sessionId, async get => {
    const url = messageUrl(sessionId, row?.seq, row?.detail_ref);
    if (!row || !key || !url) throw new Error("No complete saved message reference is available.");
    const saved = parseSavedMessage(await get(url), row.seq);
    // Normalization supplies an undefined content property even if the
    // response omitted the field. Verify the wire row before filling it in.
    if (reuse && (saved.identity_unavailable || saved.runtime_metadata?.receipt ||
        row.tool_preview_omitted?.some(field => !Object.hasOwn(saved, field)))) {
      throw new Error("The saved message does not match this call.");
    }
    const body = normalizeMessage(saved);
    if (toolReadKey(body) !== key || body.session_id != null && body.session_id !== sessionId ||
        body.body_state === "preview" || body.detail_ref != null && body.detail_ref !== row.detail_ref ||
        fields.some(field => !Object.hasOwn(body.tool_patch ?? {}, field))) {
      throw new Error("The saved message does not match this call.");
    }
    return { ...body, detail_ref: row.detail_ref };
  }, { enabled: !!row, restartOnReconnect: true, lifetime: reuse, selectedOnly: !!reuse,
    resourceKey: reference ?? JSON.stringify([key, row?.detail_ref, fields]) });
  // Pin the hit only while this reader is open, even if the view later evicts it.
  const hit = useMemo(() => reference ? reuse?.peek(reference) : undefined, [reuse, reference]);
  useLayoutEffect(() => {
    if (!reuse || !reference) return;
    if (detail.body) reuse.remember(reference, { kind: "tool", body: detail.body });
    else if (hit) reuse.touch(reference);
  }, [reuse, reference, detail.body, hit]);
  const body = detail.body ?? (hit?.kind === "tool" ? hit.body : null);
  return { ...detail, body, reload: !body && !!reference && reuse?.needsReload(reference) };
}

/** Non-step messages keep their original mounted lifetime. */
export function useMessageDetail(sessionId: string, detailRef?: string | null, seq?: number,
  { toolKey, enabled = true }: { toolKey?: string; enabled?: boolean } = {}) {
  const parse = useCallback((value: unknown) => {
    const body = parseSavedMessage(value, seq);
    if (toolKey !== undefined && (toolKey !== toolReadKey(body) || body.session_id != null && body.session_id !== sessionId)) {
      throw new Error("The saved message does not match this call.");
    }
    return body;
  }, [seq, toolKey, sessionId]);
  return useSavedRead(sessionId, messageUrl(sessionId, seq, detailRef), parse, { enabled });
}

interface MessageDetailsProps {
  step?: StepReader;
  sessionId: string; message: Message; expandWithMessage?: boolean; toolRecord?: Message;
  onBody?: (body: MessageInput | null) => void;
  children: (message: MessageInput, loadDetail?: () => void) => ReactNode;
}

export function MessageDetails(props: MessageDetailsProps) {
  if (props.step) return <StepMessageDetails {...props} step={props.step} />;
  if (props.message.root_text && props.message.body_state === "preview") return <RootMessageDetails {...props} />;
  return props.message.acpMessageParts
    ? <AcpMessageDetails {...props} parts={props.message.acpMessageParts} />
    : <SingleMessageDetails {...props} />;
}

export function useStepDetail(sessionId: string, row?: Message, reuse?: TranscriptDetails, auto = true) {
  const detail = useToolRowDetail(sessionId, row, reuse);
  const { body, busy, error, load, reload } = detail;
  useEffect(() => {
    if (!auto || !row || body || busy || error || reload) return;
    // A mount retired within this commit (including StrictMode's probe)
    // must not issue a second read or consume a retry.
    let mounted = true;
    queueMicrotask(() => { if (mounted) void load(); });
    return () => { mounted = false; };
  }, [auto, row, body, busy, error, load, reload]);
  return detail;
}

function StepMessageDetails({ step, ...props }: MessageDetailsProps & { step: StepReader }) {
  const row = step.open && props.message.body_state === "preview" ? props.toolRecord : undefined;
  const detail = useStepDetail(props.sessionId, row, step.reuse, !!props.expandWithMessage);
  return <>
    <MessageDetailView {...props} detail={detail} expandWithMessage={props.expandWithMessage || detail.reload} />
    {detail.reload && !detail.busy && !detail.error &&
      <button type="button" className="step-action underline" onClick={detail.load}>Reload full content</button>}
  </>;
}

function RootMessageDetails(props: MessageDetailsProps) {
  const { sessionId, message } = props;
  const selected = useSessionStore(state => isSelectedChat(sessionId, state));
  const span = message.root_text!;
  const source = message.runtime_metadata?.record?.source;
  const detail = useSavedResource(sessionId, async get => {
    const body = parseSavedMessage(await get(messageUrl(sessionId, message.seq, message.detail_ref)), message.seq);
    const actual = body.runtime_metadata?.record?.source;
    const purpose = body.runtime_metadata?.record?.text_purpose;
    const prefix = span.truncated ? message.content!.slice(0, -1) : message.content!;
    if (body.role !== "assistant" || body.type !== "text" || body.body_state === "preview" ||
        body.session_id != null && body.session_id !== sessionId || body.identity_unavailable ||
        !rootSourceMatches(body.runtime_metadata, span) || body.tool_input?.root_block_seq !== span.block_seq ||
        body.tool_input.acp_session_message || body.root_text?.truncated ||
        body.detail_ref != null && body.detail_ref !== message.detail_ref ||
        (purpose !== "progress" && purpose !== "final_answer") || actual?.kind !== "acp" ||
        (!message.identity_unavailable && (source?.kind !== "acp" || source.session_id !== actual.session_id ||
          source.input_group_id !== actual.input_group_id)) || typeof body.content !== "string" ||
        new TextEncoder().encode(body.content).length !== span.end || !body.content.startsWith(prefix)) {
      throw new Error("The saved message does not match this text block.");
    }
    return body;
  }, { enabled: selected, selectedOnly: true, restartOnReconnect: true,
    resourceKey: JSON.stringify([message.seq, message.detail_ref, span.request_id, span.attempt_id, span.block_seq, span.end]) });
  return <MessageDetailView {...props} detail={detail} />;
}

function AcpMessageDetails({ parts, ...props }: MessageDetailsProps & { parts: Message[] }) {
  const { sessionId, message } = props;
  const previews = parts.filter((part) => part.body_state === "preview").map((part) => ({
    seq: part.seq, url: messageUrl(sessionId, part.seq, part.detail_ref), identity: acpMessagePartKey(part),
  }));
  // Only the missing bodies own a read. Fold inline appends and participant edits
  // from the current projection even when they arrived while a GET was pending.
  const detail = useSavedResource(sessionId, async (get) => {
    const bodies = new Map<number, Message>();
    for (const { seq, url, identity } of previews) {
      if (seq === undefined || !identity) throw new Error("Missing saved session message identity.");
      const row = parseSavedMessage(await get(url), seq);
      if (acpMessagePartKey(row) !== identity || !("content" in row) || row.body_state === "preview") {
        throw new Error("The saved message does not match this session message.");
      }
      bodies.set(seq, normalizeMessage(row));
    }
    return bodies;
  }, { enabled: previews.length > 0, resourceKey: JSON.stringify(previews) });
  const bodies = detail.body;
  const body = bodies && foldAcpMessage(message, parts.map((part) =>
    part.seq === undefined ? part : bodies.get(part.seq) ?? part));
  return <MessageDetailView {...props} detail={{ ...detail, body }} />;
}

function SingleMessageDetails(props: MessageDetailsProps) {
  const { sessionId, message, toolRecord } = props;
  const detail = useMessageDetail(sessionId, message.detail_ref, message.seq ?? undefined,
    { toolKey: toolRecord && toolReadKey(toolRecord), enabled: message.body_state === "preview" });
  return <MessageDetailView {...props} detail={detail} />;
}

function MessageDetailView({ message, children, expandWithMessage = false, onBody, detail }: MessageDetailsProps & {
  detail: Pick<ReturnType<typeof useMessageDetail>, "body" | "busy" | "error" | "load">;
}) {
  const preview = message.body_state === "preview";
  const [expanded, setExpanded] = useState(true);
  const displayed = preview && expanded ? detail.body : null;
  useEffect(() => {
    onBody?.(displayed);
    return () => { if (displayed) onBody?.(null); };
  }, [onBody, displayed]);
  const load = () => {
    setExpanded(true);
    if (!detail.body && !detail.busy) void detail.load();
  };
  return <div className={preview ? `relative group/message${expandWithMessage ? "" : " min-h-12 pr-10"}` : undefined}>
    {children(displayed || message, preview && expandWithMessage ? load : undefined)}
    {preview && <PreviewMessageDetails showToggle={!expandWithMessage} showingFullMessage={Boolean(displayed)}
      busy={detail.busy} error={detail.error} onLoad={load} onCollapse={() => setExpanded(false)} />}
  </div>;
}

function PreviewMessageDetails({ showToggle, showingFullMessage, busy, error, onLoad, onCollapse }: {
  showToggle: boolean; showingFullMessage: boolean; busy: boolean; error: string;
  onLoad: () => void; onCollapse: () => void;
}) {
  const action = showingFullMessage ? "Show preview" : "View full message";
  return <>
    {showToggle && <button type="button" aria-label={action} title={action} aria-expanded={showingFullMessage}
      className="absolute top-6 right-2 rounded p-1 text-muted-foreground bg-card shadow-sm opacity-0 group-hover/message:opacity-100 focus-visible:opacity-100 [@media(hover:none)]:opacity-100 hover:text-foreground"
      disabled={busy} onClick={showingFullMessage ? onCollapse : onLoad}>
      {showingFullMessage ? <IconArrowsMinimize size={14} /> : <IconArrowsMaximize size={14} />}
    </button>}
    {(busy || error) && <div className="text-xs text-muted-foreground space-y-1">
      {busy && <p role="status">Loading full message…</p>}
      {error && <><p role="alert">{error}</p>
        <button type="button" className="step-action underline" disabled={busy} aria-expanded={showingFullMessage} onClick={onLoad}>Retry full message</button></>}
    </div>}
  </>;
}
