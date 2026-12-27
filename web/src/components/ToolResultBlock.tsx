import { Fragment, useEffect, useState } from "react";
import { IconChevronDown, IconChevronRight } from "@tabler/icons-react";
import { useSessionStore, type Message } from "../stores/sessionStore";
import { isVersionedToolOpening, withFullToolRecords } from "../lib/versionedTool";
import { useToolRowDetail } from "./MessageDetails";
import {
  toolDetailClass, toolResultCardClass, toolResultHeaderClass, toolResultIconClass, toolResultLabelClass,
  toolResultPresentation, toolResultPreviewClass, acpToolKind, pendingToolName, usesSavedAcpOutput, conflictingPaths,
} from "./toolResultPresentation";
import { effectiveToolInput } from "../lib/messagePresentation";
import { SavedChanges } from "./SavedChanges";

interface ResultReader {
  account: number;
  sessionId: string;
  window?: symbol;
  expanded: boolean;
  bodies: Message[];
}

function nextToolRead(call: Message) {
  const opening = call.tool_records?.find(isVersionedToolOpening);
  if (!opening) return;
  if (opening.tool_context_reference) return opening;
  const result = call.tool_output_message;
  if (!result) return;
  const name = pendingToolName(result);
  if (name) return name;
  const kind = acpToolKind(result);
  const field = kind === "command" ? "raw_output" : "content";
  if (kind && result.tool_patch_omitted?.includes(field)) return call.tool_writers?.[field];
}

export function ToolResultBlock({ message, call, sessionId, onExpand, onExpandedChange, receipt }: {
  message: Message; call?: Message; sessionId: string; onExpand?: () => void; onExpandedChange?: (open: boolean) => void;
  receipt?: boolean;
}) {
  const [reader, setReader] = useState<ResultReader>();
  const active = useSessionStore(state => reader?.sessionId === sessionId && reader.account === state.accountGeneration &&
    reader.window === state.messageWindows[sessionId] ? reader : undefined);
  const expanded = active?.expanded ?? false;
  const [copyStatus, setCopyStatus] = useState("Copy path");
  const patchBacked = usesSavedAcpOutput(message);
  const opening = patchBacked ? call?.tool_records?.find(isVersionedToolOpening) : undefined;
  // A single row can supply both name and output. Keep its verified body
  // while it still owns a field, even if paging reveals the name inline.
  const writers = call?.tool_writers;
  const bodies = active?.bodies.filter(body => [opening, writers?.name, writers?.content, writers?.raw_output]
    .some(row => row?.body_state === "preview" && row.detail_ref === body.detail_ref && row.seq === body.seq)) ?? [];
  const current = call && bodies.length ? withFullToolRecords(call, bodies) : call;
  const target = patchBacked && current ? nextToolRead(current) : undefined;
  const { body, load, busy, error } = useToolRowDetail(sessionId, target);
  useEffect(() => {
    if (expanded && target && !body && !busy && !error) void load();
  }, [expanded, target, body, busy, error, load]);
  if (reader && !active) setReader(undefined);
  if (active && body && !active.bodies.includes(body)) {
    setReader({ ...active, bodies: [...bodies.filter(row => row.seq !== body.seq), body] });
  }
  const shown = current?.tool_output_message ?? message;
  const presentation = toolResultPresentation(shown);
  const { errored, savedPath, label, changes, visibleExit } = presentation;
  // Keep locally verified status, but give incoming text the same preview
  // that the transcript uses to decide whether there is new output.
  const shared = !expanded && shown !== message ? toolResultPresentation(message) : presentation;
  const preview = shared.unavailable || !shared.preview ? presentation.preview : shared.preview;

  return (
    <div
      className={`${toolResultCardClass} ${
        errored
          ? "error border-destructive/50 bg-destructive/5"
          : "border-border bg-card"
      }`}
    >
      <button
        type="button"
        /* `pr-12` — the same reserved corner. */
        className={`${toolResultHeaderClass} hover:bg-accent/50 transition-colors`}
        aria-expanded={expanded}
        onClick={() => {
          if (!expanded && !target && !bodies.length && (!patchBacked || opening)) onExpand?.();
          onExpandedChange?.(!expanded);
          const state = useSessionStore.getState();
          setReader({ account: state.accountGeneration, sessionId, window: state.messageWindows[sessionId],
            expanded: !expanded, bodies });
        }}
      >
        <span className={toolResultIconClass}>
          {expanded ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
        </span>
        <span
          className={`${toolResultLabelClass} ${
            errored ? "text-destructive" : "text-green-700"
          }`}
          data-tool-result-error={errored || undefined}
          data-tool-result-exit={visibleExit}
        >
          {receipt ? "Tool details" : label}
        </span>
        {!expanded && !receipt && (
          <code className={toolResultPreviewClass}>
            {preview}
          </code>
        )}
      </button>
      {savedPath && <div className="px-3 pb-2 space-y-1 text-xs">
        <code className="block select-text break-all" data-tool-result-path>{savedPath}</code>
        <div className="flex gap-3">
          <button type="button" className="step-action underline" onClick={() => {
            if (!navigator.clipboard) { setCopyStatus("Copy unavailable"); return; }
            navigator.clipboard.writeText(savedPath).then(() => setCopyStatus("Copied"), () => setCopyStatus("Copy failed"));
          }}>{copyStatus}</button>
          <button type="button" className="step-action underline" onClick={() => useSessionStore.getState().openViewer(sessionId, savedPath)}>
            Open in viewer
          </button>
        </div>
        <p className="text-muted-foreground">If the viewer cannot open this path, open it on the host. The original file may change or disappear.</p>
      </div>}
      {expanded && busy && <p role="status">Loading saved changes…</p>}
      {expanded && error && <p role="alert">{error} <button type="button" onClick={load}>Retry saved changes</button></p>}
      {expanded && changes.length > 0 && <SavedChanges changes={changes}
        conflict={conflictingPaths(shown, current && effectiveToolInput(current), changes)} />}
      {expanded && <ToolOutput presentation={presentation} />}
    </div>
  );
}

function OutputText({ text }: { text: string }) {
  // Updating a Text node resets a browser selection in it. Keep the saved
  // prefix in its own node so only the ellipsis changes on expansion.
  const [split] = useState(() => text.endsWith("…") ? text.length - 1 : 0);
  return split ? <>{text.slice(0, split)}{text.slice(split)}</> : text;
}

export function ToolOutput({ presentation }: { presentation: ReturnType<typeof toolResultPresentation> }) {
  const { parts, extra, errored } = presentation;
  const sections = parts();
  const [open, setOpen] = useState(false);
  return <>
      {sections.length > 0 && (
        <pre
          className={`${toolDetailClass} ${
            errored
              ? "border-destructive/30 bg-destructive/5 text-destructive"
              : "border-border bg-muted/40 text-foreground"
          }`}
        >
          {sections.map(({ field, text }, index) => <Fragment key={field ?? index}>
            {index > 0 && "\n\n"}
            {field ? <span data-tool-field={field}><OutputText text={text} /></span> : text}
          </Fragment>)}
        </pre>
      )}
      {extra && Object.keys(extra).length > 0 && <div className="px-4 py-2 text-xs">
        <button type="button" aria-expanded={open} onClick={() => setOpen(!open)}>Command details</button>
        {open && <pre className="whitespace-pre-wrap break-words">{JSON.stringify(extra, null, 2)}</pre>}
      </div>}
    </>;
}
