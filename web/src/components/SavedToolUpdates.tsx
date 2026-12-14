import { useCallback, useEffect, useState, type ReactNode } from "react";
import { useSessionStore, type Message, type ToolHistoryReadScope } from "../stores/sessionStore";
import { normalizeMessage, type MessageInput } from "../lib/turnOutcome";
import { hasVerifiedToolOpening, isVersionedToolOpening, savedToolRowKey, versionedToolOrigin, withFullToolRecords, withSavedToolContexts } from "../lib/versionedTool";
import { MessageDetails, SavedMessageRecord, messageUrl, parseSavedMessage, useSavedRead } from "./MessageDetails";

function SavedToolUpdate({ sessionId, row, onBody }: {
  sessionId: string; row: Message; onBody: (seq: number, body: MessageInput | null) => void;
}) {
  const seq = row.seq!;
  const display = useCallback((body: MessageInput | null) => onBody(seq, body), [onBody, seq]);
  return <MessageDetails sessionId={sessionId} message={row} onBody={display} toolRecord={row}>
    {(body) => {
      const saved = { ...body };
      delete saved.tool_context;
      delete saved.tool_context_refs;
      return <SavedMessageRecord message={saved} label="Saved tool update" />;
    }}
  </MessageDetails>;
}

interface Props {
  sessionId: string; message: Message; children: (projected: Message, updates: ReactNode) => ReactNode;
}

/** Complete saved patch bodies in the mounted reader and replay all later rows. */
export function SavedToolUpdates(props: Props) {
  return props.message.tool_records ? <ToolUpdateReader {...props} /> : props.children(props.message, undefined);
}

interface ContextRead {
  body: MessageInput;
  publicationScope: () => ToolHistoryReadScope | undefined;
}

function ToolContextRead({ sessionId, anchor, onContext }: {
  sessionId: string; anchor: Message; onContext: (seq: number, value: ContextRead | null) => void;
}) {
  const anchorSeq = anchor.seq!;
  const anchorKey = savedToolRowKey(anchor);
  const origin = versionedToolOrigin(anchor.runtime_metadata);
  const parse = useCallback((value: unknown) => {
    const page = value as { message?: unknown; predecessors?: MessageInput[]; references?: MessageInput["tool_context_refs"] } | null;
    const row = parseSavedMessage(page?.message, anchorSeq);
    const withContext = { ...row, tool_context: page?.predecessors, tool_context_refs: page?.references };
    if (!anchorKey || anchorKey !== savedToolRowKey(row) || !origin || !hasVerifiedToolOpening(withContext, origin) ||
        [row, ...page?.predecessors ?? []].some(item => item.session_id != null && item.session_id !== sessionId ||
          item.detail_ref != null && !messageUrl(sessionId, item.seq, item.detail_ref)) ||
        page?.references?.some(ref => !messageUrl(sessionId, ref.seq, ref.detail_ref))) {
      throw new Error("The saved tool opening could not be verified for this call.");
    }
    return withContext;
  }, [anchorSeq, anchorKey, origin, sessionId]);
  const url = `/api/sessions/${encodeURIComponent(sessionId)}/messages/${anchorSeq}/tool-context`;
  const { body, load, error, publicationScope } = useSavedRead(sessionId, url, parse, { publish: true });
  useEffect(() => {
    void load();
  }, [load]);
  useEffect(() => {
    const scope = publicationScope();
    if (!body || !scope) return;
    onContext(anchorSeq, { body, publicationScope });
    useSessionStore.getState().attachToolContext(sessionId, body, scope);
    return () => onContext(anchorSeq, null);
  }, [body, sessionId, publicationScope, onContext, anchorSeq]);
  if (error) return <p role="alert">{error} <button type="button" onClick={load}>Retry saved tool history</button></p>;
  return anchor.tool_context_deferred && !body ? <p role="status">Loading earlier saved tool fields…</p> : null;
}

function ToolUpdateReader({ sessionId, message, children }: Props) {
  const account = useSessionStore((state) => state.accountGeneration);
  const window = useSessionStore((state) => state.messageWindows[sessionId]);
  const [contexts, setContexts] = useState(() => new Map<number, ContextRead>());
  const onContext = useCallback((seq: number, value: ContextRead | null) => {
    setContexts((current) => {
      const next = new Map(current);
      if (value) next.set(seq, value);
      else next.delete(seq);
      return next;
    });
  }, []);
  const records = message.tool_records ?? [];
  const anchors = records.filter((row) => row.tool_context_deferred && row.seq !== undefined);
  const source = message.runtime_metadata?.record?.source.kind;
  if (!anchors.length && (source === "acp" || source === "agy_transcript") && !records.some(isVersionedToolOpening)) {
    const first = records.find((row) => row.seq !== undefined && (row.type === "tool_result" || row.tool_patch?.mode === "update"));
    if (first) anchors.push(first);
  }
  const [detail, setDetail] = useState<{ account: number; window: typeof window; bodies: Map<number, Message> }>();
  const onBody = useCallback((seq: number, body: MessageInput | null) => {
    setDetail((previous) => {
      const current = previous?.account === account && previous.window === window ? previous : undefined;
      if (!body && !current?.bodies.has(seq)) return previous;
      const bodies = new Map(current?.bodies);
      if (body) bodies.set(seq, normalizeMessage(body));
      else bodies.delete(seq);
      return { account, window, bodies };
    });
  }, [account, window]);
  const currentContexts = new Map<number, MessageInput>();
  for (const [seq, context] of contexts) {
    if (context.publicationScope()) currentContexts.set(seq, context.body);
  }
  const call = withSavedToolContexts(message, currentContexts);
  const coveredThrough = call.tool_records?.filter((row) => row.tool_context_complete).at(-1)?.seq ?? -1;
  const projected = detail?.account === account && detail.window === window
    ? withFullToolRecords(call, detail.bodies.values()) : call;
  const updates = call.tool_records?.filter((row) => row.type === "tool_patch" && row.body_state === "preview"
    && row.seq !== undefined && row.seq !== call.seq);
  return <>
    {children(projected, updates?.map((row) => <SavedToolUpdate key={row.seq} sessionId={sessionId} row={row} onBody={onBody} />))}
    {anchors.filter((anchor) => anchor.seq! >= coveredThrough)
      .map((anchor) => <ToolContextRead key={savedToolRowKey(anchor)} sessionId={sessionId} anchor={anchor} onContext={onContext} />)}
  </>;
}
