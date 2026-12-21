import { useState, type ReactNode } from "react";
import { IconChevronDown, IconChevronRight, IconTool } from "@tabler/icons-react";
import type { Message } from "../stores/sessionStore";
import { effectiveToolInput } from "../lib/messagePresentation";
import { parentHelperKey, unnamedReceipt } from "../lib/nativeOutput";
import { normalizeMessage } from "../lib/turnOutcome";
import { versionedToolOrigin, withFullToolRecord } from "../lib/versionedTool";
import { MessageDetails, SavedMessageRecord } from "./MessageDetails";
import { SavedToolUpdates } from "./SavedToolUpdates";
import { ToolInputDetails } from "./ToolInputDetails";
import { ToolResultBlock } from "./ToolResultBlock";
import { collaborationLabel, fileChangePath, foldedSuccess, toolResultPresentation } from "./toolResultPresentation";

const absentToolRow: Message = { role: "tool", type: "tool_result" };

/** Chat and helper details share a reader. Only chat provides receipt controls. */
export function ToolRecord({ sessionId, message, onResultToggle, controls }: {
  sessionId: string;
  message: Message;
  onResultToggle?: (open: boolean) => void;
  controls?: (shown: Message) => ReactNode;
}) {
  const call = versionedToolOrigin(message.runtime_metadata);
  const anchor = message.tool_result_anchor !== undefined ? message.tool_output_message ?? message : message;
  // Keep the settlement in the same reader when paging supplies its opener.
  const orphan = !message.tool_records && message.type === "tool_result";
  return <SavedToolUpdates key={JSON.stringify([sessionId, call ?? anchor.seq, call ? "tool" : anchor.detail_ref])}
    sessionId={sessionId} message={message}>{(projected, updates) =>
    <MessageDetails sessionId={sessionId} message={orphan ? absentToolRow : projected} expandWithMessage
      toolRecord={projected.tool_records?.find(row => row.seq === projected.seq) ?? projected}>{(body, loadDetail) => {
        if (!orphan && body !== projected && projected.identity_unavailable) {
          return <SavedMessageRecord message={body} label="Full saved message record" />;
        }
        const visible = orphan || body === projected ? projected : withFullToolRecord(projected, normalizeMessage(body));
        const result = visible.tool_output_message ?? (visible.type === "tool_result" ? visible : undefined);
        return <MessageDetails sessionId={sessionId} message={result ?? absentToolRow}
          toolRecord={result} expandWithMessage>{(settlement, loadResult) => {
            if (result?.identity_unavailable && settlement !== result) {
              return <SavedMessageRecord message={settlement} label="Full saved message record" />;
            }
            let shown = result && settlement !== result ? withFullToolRecord(visible, normalizeMessage(settlement)) : visible;
            // A full old exec receipt also lacks the action recovered from its opener.
            if (orphan && settlement !== result && unnamedReceipt(shown) && collaborationLabel(message) &&
                parentHelperKey(shown.runtime_metadata) === parentHelperKey(message.runtime_metadata)) {
              shown = { ...shown, tool_name: message.tool_name };
            }
            return <>
              {shown.type !== "tool_result" && <ToolUseBlock message={shown} onExpand={loadDetail} updates={updates} />}
              {result && !foldedSuccess(shown.tool_output_message) && <ToolResultBlock sessionId={sessionId} call={shown}
                onExpand={loadResult} onExpandedChange={onResultToggle} message={shown.tool_output_message ?? shown} />}
              {shown.type === "tool_result" && updates}
              {controls?.(shown)}
            </>;
          }}</MessageDetails>;
      }}</MessageDetails>}
  </SavedToolUpdates>;
}

function ToolUseBlock({
  message,
  onExpand,
  updates,
}: {
  message: Message;
  onExpand?: () => void;
  updates: ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  const input = effectiveToolInput(message);
  const action = collaborationLabel(message);
  const folded = foldedSuccess(message.tool_output_message);
  const args = input && typeof input === "object" && !Array.isArray(input) ? input as Record<string, unknown> : undefined;
  const preview = [args?.CommandLine, args?.command, args?.Path, args?.file_path, args?.path, fileChangePath(message)]
    .find((value): value is string => typeof value === "string" && value.length > 0);

  return (
    <div className="space-y-1.5">
      <div className="msg msg-tool overflow-hidden rounded-lg border border-gray-300 bg-gray-50">
        <button
          type="button"
          /* `pr-12`, like every other shape: the hover timestamp lives in
             this corner, and a long tool argument would run under it. */
          className="tool-header flex w-full min-w-0 items-center gap-1.5 pl-2 py-2 pr-12 text-left font-mono text-[12px] transition-colors hover:bg-gray-100"
          aria-expanded={expanded}
          onClick={() => { if (!expanded) onExpand?.(); setExpanded(!expanded); }}
        >
          <span className="tool-icon text-muted-foreground shrink-0">
            {expanded ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
          </span>
          <IconTool size={14} className="text-primary shrink-0" />
          <span className={`tool-name min-w-0 font-medium text-primary ${expanded
            ? "[overflow-wrap:anywhere]" : "shrink-0 truncate max-w-[min(28ch,calc(100%_-_3rem))]"}`}>
            {action ? `${action} · ${message.tool_name}` : message.tool_name}
          </span>
          {folded && <span className="min-w-0 truncate text-green-700">Completed</span>}
          {preview && (
            <code className="tool-preview truncate text-xs text-muted-foreground font-mono">
              {preview.slice(0, 120)}
            </code>
          )}
        </button>
        {expanded && <>
          <ToolInputDetails message={message} />
          {folded && <p className="px-4 py-2 text-xs">{toolResultPresentation(message.tool_output_message!).detail()}</p>}
          {message.tool_output_capture ? <pre className="tool-detail whitespace-pre-wrap break-words px-4 py-2.5 font-mono text-xs">
            {toolResultPresentation(message).detail()}
          </pre> : <>
            {message.tool_content && !message.tool_output_message &&
              <pre className="tool-detail whitespace-pre-wrap break-words px-4 py-2.5 font-mono text-xs">
                {JSON.stringify(message.tool_content, null, 2)}
              </pre>}
            {!message.tool_output_message && Object.hasOwn(message, "tool_raw_output") && message.tool_raw_output !== null &&
              <pre className="tool-detail whitespace-pre-wrap break-words px-4 py-2.5 font-mono text-xs">
                {JSON.stringify(message.tool_raw_output, null, 2)}
              </pre>}
          </>}
          {updates}
        </>}
      </div>
    </div>
  );
}
