import { memo, useContext, useLayoutEffect, useMemo, useState, type ReactNode } from "react";
import { IconChevronDown, IconChevronRight, IconTool } from "@tabler/icons-react";
import { useSessionStore, type Message } from "../stores/sessionStore";
import { effectiveToolInput } from "../lib/messagePresentation";
import { toolReadKey } from "../lib/toolIdentity";
import { ordinaryEngine, stepKey } from "../lib/ordinarySteps";
import { TranscriptExpansion, useTranscriptExpansion, type StepReader } from "./transcriptExpansion";
import { parentHelperKey, unnamedReceipt } from "../lib/nativeOutput";
import { normalizeMessage } from "../lib/turnOutcome";
import { versionedToolOrigin, withFullToolRecord } from "../lib/versionedTool";
import { MessageDetails, SavedMessageRecord } from "./MessageDetails";
import { SavedToolUpdates } from "./SavedToolUpdates";
import { ToolInputDetails } from "./ToolInputDetails";
import { ToolResultBlock, ToolOutput } from "./ToolResultBlock";
import { bindStepBody } from "./chatOutputVisibility";
import { collaborationLabel, fileChangePath, foldedSuccess, shortFailure, shortTarget, shortToolAction, stepOutput, taskRecordMode, toolResultPresentation } from "./toolResultPresentation";

const absentToolRow: Message = { role: "tool", type: "tool_result" };

interface ToolRecordProps {
  sessionId: string;
  message: Message;
  onResultToggle?: (open: boolean) => void;
  controls?: (shown: Message) => ReactNode;
}

// Cards mount beside the readers. Once a result has its own button, keep
// that button through receipt verification, snapshot updates and retries.
function ReceiptLayout({ sessionId, message, result, updates, loadDetail, loadResult, onResultToggle, controls }: ToolRecordProps & {
  result?: Message; updates: ReactNode; loadDetail?: () => void; loadResult?: () => void;
}) {
  const account = useSessionStore(state => state.accountGeneration);
  const window = useSessionStore(state => state.messageWindows[sessionId]);
  const mode = useSessionStore(state => controls ? taskRecordMode(message, sessionId, state) : "original");
  const key = result && toolReadKey(result);
  const separate = !!result && (mode === "original" || !!result.tool_receipt_deferred);
  const [owner, setOwner] = useState({ account, window, key, separate, open: false, revision: 0 });
  if (owner.account !== account || owner.window !== window || owner.key !== undefined && owner.key !== key) {
    setOwner({ account, window, key, separate, open: false, revision: owner.revision + 1 });
  } else if (owner.key !== key || separate && !owner.separate) {
    // The first settlement belongs to the already mounted opening.
    setOwner({ ...owner, key, separate: owner.separate || separate });
  }
  const combined = !owner.separate && mode !== "original";
  const compact = mode === "receipt";
  return <>
    {(combined || message.type !== "tool_result") &&
      <ToolUseBlock key={`call:${owner.revision}`} message={message} updates={updates}
        mode={combined ? mode : "original"} compact={!combined && compact && !owner.open}
        onExpand={() => { loadDetail?.(); if (combined) loadResult?.(); }} />}
    {!combined && result && !foldedSuccess(message.tool_output_message) &&
      <ToolResultBlock key={`result:${owner.revision}`} sessionId={sessionId} call={message} receipt={compact}
        message={message.tool_output_message ?? message} onExpand={loadResult}
        onExpandedChange={open => { setOwner({ ...owner, open }); onResultToggle?.(open); }} />}
    {!combined && message.type === "tool_result" && updates}
    {controls?.(message)}
  </>;
}

/** Chat and helper details share a reader. Only chat provides receipt controls. */
export function ToolRecord(props: ToolRecordProps) {
  const { message, controls } = props;
  const ordinary = !!ordinaryEngine(message);
  const member = controls && ordinary ? stepKey(message) : undefined;
  const view = useContext(TranscriptExpansion);
  const reuse = member ? view?.reuse : undefined;
  const open = !!(member && view?.active && view.details.has(member));
  useLayoutEffect(() => {
    if (member && open) reuse?.watchStep(member, message);
  }, [member, open, reuse, message]);
  // Toggling a different detail leaves both saved-row readers unchanged.
  const step = useMemo(() => reuse && { open, reuse }, [open, reuse]);
  return <ToolReader {...props} ordinary={ordinary} step={step} />;
}

const ToolReader = memo(function ToolReader({ sessionId, message, onResultToggle, controls, ordinary, step }:
  ToolRecordProps & { ordinary: boolean; step?: StepReader }) {
  const call = versionedToolOrigin(message.runtime_metadata);
  const anchor = message.tool_result_anchor !== undefined ? message.tool_output_message ?? message : message;
  // Keep the settlement in the same reader when paging supplies its opener.
  const orphan = message.type === "tool_result";
  return <SavedToolUpdates key={JSON.stringify([sessionId, call ?? anchor.seq, call ? "tool" : anchor.detail_ref])}
    sessionId={sessionId} message={message} step={ordinary} reuseStep={step}>{(projected, updates) =>
    <MessageDetails sessionId={sessionId} message={orphan ? absentToolRow : projected} expandWithMessage step={step}
      toolRecord={projected.tool_records?.find(row => row.seq === projected.seq) ?? projected}>{(body, loadDetail) => {
        if (!orphan && body !== projected && projected.identity_unavailable) {
          return <SavedMessageRecord message={body} label="Full saved message record" />;
        }
        const visible = orphan || body === projected ? projected : withFullToolRecord(projected, normalizeMessage(body));
        const result = visible.tool_output_message ?? (visible.type === "tool_result" ? visible : undefined);
        return <MessageDetails sessionId={sessionId} message={result ?? absentToolRow}
          toolRecord={projected.tool_records?.find(row => row.seq === result?.seq) ?? result}
          expandWithMessage step={step}>{(settlement, loadResult) => {
            if (result?.identity_unavailable && settlement !== result) {
              return <SavedMessageRecord message={settlement} label="Full saved message record" />;
            }
            let shown = result && settlement !== result ? withFullToolRecord(visible, normalizeMessage(settlement)) : visible;
            // A full old exec receipt also lacks the action recovered from its opener.
            if (orphan && settlement !== result && unnamedReceipt(shown) && collaborationLabel(message) &&
                parentHelperKey(shown.runtime_metadata) === parentHelperKey(message.runtime_metadata)) {
              shown = { ...shown, tool_name: message.tool_name };
            }
            const engine = ordinaryEngine(shown);
            if (engine) return <StepRecord message={shown} engine={engine} updates={updates} member={controls && stepKey(message)}
              onExpand={() => { loadDetail?.(); loadResult?.(); }} />;
            return <ReceiptLayout sessionId={sessionId} message={shown} result={result} updates={updates}
              loadDetail={loadDetail} loadResult={loadResult} controls={controls} onResultToggle={onResultToggle} />;
          }}</MessageDetails>;
      }}</MessageDetails>}
  </SavedToolUpdates>;
});

type StepEngine = NonNullable<ReturnType<typeof ordinaryEngine>>;

function stepStatus(engine: StepEngine, { action, outcome, result, status, code }: ReturnType<typeof shortToolAction>) {
  if (outcome) return outcome;
  if (!result) return status === "inProgress" || status === "in_progress" ? "Running" : "Awaiting result";
  if (result.is_error !== false) return "Unknown";
  if (engine === "claude") return action === "Bash" ? "Tool returned" : undefined;
  if (status !== "completed" || engine === "codex" && code !== 0) return "Unknown";
}

function StepRecord({ message, engine, updates, onExpand, member }: {
  message: Message; engine: StepEngine; member?: string;
  updates: ReactNode; onExpand: () => void;
}) {
  const [expanded, setExpanded] = useTranscriptExpansion(member);
  const facts = shortToolAction(message);
  const { action, outcome, result, code } = facts;
  const output = stepOutput(message);
  const target = shortTarget(message);
  const state = stepStatus(engine, facts);
  const failure = !expanded && outcome && result && shortFailure(result);
  return <div className="msg msg-tool min-w-0" data-step-key={member}
    ref={node => { if (node && member) bindStepBody(node, message); }}>
    <button type="button" className="step-heading tool-header" aria-expanded={expanded}
      onClick={event => {
        if (!expanded) onExpand();
        else event.currentTarget.focus({ preventScroll: true });
        setExpanded(!expanded);
      }}>
      {expanded ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
      <span className="tool-name truncate">{action}</span>
      {target && <> <code className="truncate">{target}</code></>}
      {state && <> <span className={`step-state ${outcome ? "text-destructive" : ""}`}
        data-tool-result-error={outcome ? true : undefined}>{state}</span></>}
      {failure && <> <span className="truncate" data-step-failure>{failure}</span></>}
    </button>
    {expanded && <>
      <ToolInputDetails message={message} />
      {code !== undefined && <div className="px-4 text-xs">Exit {code}</div>}
      {output && <div className="msg-tool-result"><ToolOutput presentation={toolResultPresentation(output)} /></div>}
      {updates}
    </>}
  </div>;
}

function toolPreview(message: Message, input: unknown) {
  const args = input && typeof input === "object" && !Array.isArray(input) ? input as Record<string, unknown> : undefined;
  return [args?.CommandLine, args?.command, args?.Path, args?.file_path, args?.path, fileChangePath(message)]
    .find((value): value is string => typeof value === "string" && value.length > 0)?.slice(0, 120);
}

function ToolUseBlock({
  message,
  mode,
  compact,
  onExpand,
  updates,
}: {
  message: Message;
  mode: ReturnType<typeof taskRecordMode>;
  compact?: boolean;
  onExpand?: () => void;
  updates: ReactNode;
}) {
  const [expanded, setExpanded] = useState(false);
  const input = effectiveToolInput(message);
  const action = collaborationLabel(message);
  const folded = foldedSuccess(message.tool_output_message);
  const combined = mode !== "original";
  // Use the same header height before and after a launch is confirmed.
  const task = combined || message.tool_name === "mcp__bg__run" || message.tool_name === "mcp__ask_agent__ask";
  const output = combined && stepOutput(message);
  const preview = !task && toolPreview(message, input);

  return (
    <div className={compact && !expanded ? "hidden focus-within:block" : "space-y-1.5"}>
      <div className={task ? "msg msg-tool min-w-0" : "msg msg-tool overflow-hidden rounded-lg border border-gray-300 bg-gray-50"}>
        <button
          type="button"
          /* `pr-12`, like every other shape: the hover timestamp lives in
             this corner, and a long tool argument would run under it. */
          className={task ? "step-heading tool-header" :
            "tool-header flex w-full min-w-0 items-center gap-1.5 pl-2 py-2 pr-12 text-left font-mono text-[12px] transition-colors hover:bg-gray-100"}
          aria-expanded={expanded}
          onClick={() => { if (!expanded) onExpand?.(); setExpanded(!expanded); }}
        >
          <span className="tool-icon text-muted-foreground shrink-0">
            {expanded ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
          </span>
          {!task && <IconTool size={14} className="text-primary shrink-0" />}
          <span className={`tool-name min-w-0 font-medium text-primary ${expanded
            ? "[overflow-wrap:anywhere]" : "shrink-0 truncate max-w-[min(28ch,calc(100%_-_3rem))]"}`}>
            {mode === "receipt" ? "Tool details" : action ? `${action} · ${message.tool_name}` : message.tool_name}
          </span>
          {mode === "task-start" && output && <span className="step-state">
            {output.is_error === false ? "Tool returned" : "Unknown"}
          </span>}
          {folded && <span className="min-w-0 truncate text-green-700">Completed</span>}
          {preview && (
            <code className="tool-preview truncate text-xs text-muted-foreground font-mono">
              {preview}
            </code>
          )}
        </button>
        {expanded && <>
          <ToolInputDetails message={message} />
          {folded && <p className="px-4 py-2 text-xs">{toolResultPresentation(message.tool_output_message!).detail()}</p>}
          {output ? <div className="msg-tool-result"><ToolOutput presentation={toolResultPresentation(output)} /></div>
          : message.tool_output_capture ? <pre className="tool-detail whitespace-pre-wrap break-words px-4 py-2.5 font-mono text-xs">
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
