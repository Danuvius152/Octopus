import { Component, Fragment, createRef, memo, useContext, useLayoutEffect, useMemo, useState } from "react";
import { useShallow } from "zustand/react/shallow";
import {
  IconChevronDown,
  IconChevronRight,
  IconCircleCheck,
  IconAlertTriangle,
  IconPlayerStop,
  IconHelpCircle,
  IconTerminal2,
  IconUsersGroup,
} from "@tabler/icons-react";

import { useSessionStore, type Message, type StreamingItem, type SubagentRun } from "../stores/sessionStore";
import { helperParent, nativeAnswer, nativeCardId, nativeCardKey, nativeCardRows, nativeCardState, nativeDetailAnchor, nativeWorkKey, nativeWorkPreviews } from "../lib/nativeOutput";
import { projectToolCall, readRuntimeMetadata } from "../lib/toolIdentity";
import { NativeSubagentDetails } from "./NativeSubagentDetails";
import { TranscriptOutputLayout, collapsedHelperAnswerClass, helperAnswerCardWidthClass } from "./chatOutputVisibility";
import { useStreamingTextNode } from "../hooks/useStreamingTextNode";
import { helperBrief } from "./toolResultPresentation";

function invocationLabels(row?: Message) {
  const invocation = row?.helper_invocation ?? (row?.acp_subagent_invocation ? row : undefined);
  if (!invocation) return;
  const input = invocation.tool_input;
  const label = (value: unknown) => typeof value === "string" ? value.trim().slice(0, 1024) : "";
  return { role: label(input?.name), kind: label(input?.acp_type), task: label(input?.description),
    status: input?.status === "unknown" ? "returned" : input?.status === "cancelled" ? "cancelled" :
      input?.status === "failed" ? "failed" : undefined };
}

export function NativeSubagentCard({ sessionId, cardId, owner, row, parent }: {
  sessionId: string; cardId?: string; owner?: string; row?: Message; parent?: Message;
}) {
  const id = row ? nativeCardId(row) : cardId;
  const reference = row ? nativeCardKey(row) : owner;
  const boundWork = row?.runtime_metadata?.native
    ? row.helper_work ?? nativeWorkKey(row.runtime_metadata, row.tool_input?.native_thread_id, row.tool_input?.native_turn_id)
    : undefined;
  const receipt = useSessionStore((s) => parent && projectToolCall(parent, s.messages[sessionId]).result);
  const labels = invocationLabels(row);
  const parentStatus = labels?.status ?? (parent ? receipt ? receipt.is_error ? "failed" : "returned" : "started" :
    row && helperParent(row) ? "unavailable in this view" : undefined);
  const thread = row?.tool_input?.native_thread_id;
  const brief = typeof thread === "string" ? helperBrief(parent, thread) || helperBrief(receipt, thread) : labels?.task;
  // Transcript projection can reconstruct a row on every append. Pass only
  // the facts that bind the card, leaving its body to the work subscription.
  return <ObservedCard sessionId={sessionId} id={id} reference={reference} boundWork={boundWork}
    parentStatus={parentStatus} brief={brief} role={labels?.role} kind={labels?.kind} invocation={row?.acp_subagent_invocation === true}
    acp={parent?.runtime_metadata?.record?.source.kind === "acp"}
    collaboration={parent?.tool_name?.startsWith("subagent:") === true}
    verified={Boolean(readRuntimeMetadata(row?.runtime_metadata))} mount={row?.helper_mount_key} />;
}

const ObservedCard = memo(function ObservedCard({
  sessionId, id, reference, boundWork, parentStatus, brief, role, kind, acp, collaboration, invocation, verified, mount,
}: {
  sessionId: string; id?: string; reference?: string; boundWork?: string; parentStatus?: string; brief?: string;
  acp: boolean; collaboration: boolean; invocation: boolean; verified: boolean; mount?: string;
  role?: string; kind?: string;
}) {
  const snapshot = useSessionStore((s) => {
    const runs = s.subagents[sessionId];
    if (!runs) return undefined;
    if (reference) return runs[reference];
    if (!id) return undefined;
    const matching = Object.values(runs).filter((run) => run.card_id === id);
    return matching.length === 1 ? matching[0] : undefined;
  });
  // Saved facts own the collected body and its detail anchor. Live deltas
  // only compose the current preview.
  const messages = useSessionStore(useShallow((s) =>
    nativeCardRows(s.messages[sessionId], id, snapshot, reference, boundWork)));
  const saved = useMemo(() => id ? nativeCardState(messages, id, snapshot, reference, boundWork) : snapshot,
    [messages, id, snapshot, reference, boundWork]);
  const anchorSeq = useMemo(() => saved ? nativeDetailAnchor(messages, saved) : undefined, [messages, saved]);
  const work = saved && nativeWorkKey(saved.runtime_metadata, saved.native_thread_id, saved.native_turn_id);
  const streaming = useSessionStore(useShallow((s) => nativeWorkPreviews(s.streamingItems[sessionId], work)));
  const answer = useMemo(() => saved && nativeAnswer(saved, streaming, messages), [messages, saved, streaming]);
  const invocationOnly = invocation || acp && !work;
  // The opener can be outside the saved window. Keep the original compact
  // layout unless the work or its parent identifies a different presentation.
  const classic = !collaboration && !acp && !invocation && !saved?.acp_subagent_invocation &&
    !saved?.runtime_metadata?.native && !saved?.runtime_metadata?.record && !saved?.native_thread_id;
  const displayKey = verified ? reference : work;
  const mountKey = mount ?? displayKey;
  const livePrompt = saved?.runtime_metadata?.native &&
    (!saved.tool_call_id || saved.tool_call_id !== saved.runtime_metadata.tool_call_id) ? undefined : saved?.prompt;
  return <SubagentCard key={JSON.stringify([sessionId, mountKey ?? id])}
    sessionId={sessionId} observedRun={saved} answer={answer} detailAnchor={anchorSeq} streaming={streaming}
    displayKey={displayKey} mountKey={mountKey} parentStatus={parentStatus} invocationOnly={invocationOnly}
    role={role} kind={kind} prompt={livePrompt || brief} classic={classic} />;
});

type HelperAnswer = ReturnType<typeof nativeAnswer>;

function AnswerText({ text }: { text: string }) {
  const ref = useStreamingTextNode(text);
  return <span ref={ref} />;
}

interface AnswerBodyProps { answer: HelperAnswer; className: string; expanded?: boolean }
interface AnswerSelection {
  range: Range;
  anchor: Node;
  anchorOffset: number;
  focus: Node;
  focusOffset: number;
}

class HelperAnswerBody extends Component<AnswerBodyProps, object, AnswerSelection | null> {
  private body = createRef<HTMLParagraphElement>();

  getSnapshotBeforeUpdate(): AnswerSelection | null {
    const body = this.body.current;
    const selection = body?.ownerDocument.getSelection();
    if (!body || !selection || selection.isCollapsed || !selection.anchorNode || !selection.focusNode ||
      !body.contains(selection.anchorNode) || !body.contains(selection.focusNode)) return null;
    return { range: selection.getRangeAt(0), anchor: selection.anchorNode, anchorOffset: selection.anchorOffset,
      focus: selection.focusNode, focusOffset: selection.focusOffset };
  }

  componentDidUpdate(_props: AnswerBodyProps, _state: object, saved: AnswerSelection | null) {
    const body = this.body.current;
    const selection = body?.ownerDocument.getSelection();
    if (!saved || !body || !selection?.rangeCount || selection.getRangeAt(0) !== saved.range) return;
    const { anchor, anchorOffset, focus, focusOffset } = saved;
    if (selection.anchorNode === anchor && selection.anchorOffset === anchorOffset &&
      selection.focusNode === focus && selection.focusOffset === focusOffset) return;
    // A keyed segment can move during completion. The DOM collapses its
    // Range in place even when the selected Text nodes themselves survive.
    if (body.contains(anchor) && body.contains(focus) &&
      anchorOffset <= (anchor instanceof Text ? anchor.length : anchor.childNodes.length) &&
      focusOffset <= (focus instanceof Text ? focus.length : focus.childNodes.length)) {
      selection.setBaseAndExtent(anchor, anchorOffset, focus, focusOffset);
    }
  }

  render() {
    const { answer, className } = this.props;
    return <p ref={this.body} className={className}>{answer.parts.map((part, index) => <Fragment key={part.id}>
      {part.separator}
      {this.props.expanded && answer.parts[index - 1]?.final && !part.final &&
        <span data-output-heading className="block"><Label>Output</Label></span>}
      <AnswerText text={part.text} />
    </Fragment>)}</p>;
  }
}

const stopReasons: Record<string, string> = {
  parent_done: "Parent turn ended before completion",
  parent_error: "Parent execution failed before completion",
  parent_timeout: "Parent execution timed out",
  user_stop: "Stopped by you",
  service_shutdown: "Service shut down",
  work_cancelled: "Delegated work cancelled",
  process_ended: "Execution ended without a confirmed result",
  native_interrupted: "Helper execution was interrupted",
  native_shutdown: "Helper execution shut down",
  native_cancelled: "Helper execution was cancelled",
  native_not_found: "Helper could not be found",
  overlapping_execution: "Another execution began before a result was confirmed",
};

/** Display the resolved work observation at its transcript entry. */
function SubagentCard({
  sessionId,
  observedRun: run,
  answer: observedAnswer,
  detailAnchor,
  streaming,
  displayKey,
  mountKey,
  parentStatus,
  invocationOnly,
  role,
  kind,
  classic,
  prompt,
}: {
  sessionId: string;
  observedRun?: SubagentRun;
  answer?: HelperAnswer;
  detailAnchor?: number;
  streaming?: Record<string, StreamingItem>;
  displayKey?: string;
  mountKey?: string;
  parentStatus?: string;
  invocationOnly?: boolean;
  role?: string;
  kind?: string;
  classic: boolean;
  prompt?: string;
}) {
  const account = useSessionStore((s) => s.accountGeneration);
  const work = run && nativeWorkKey(run.runtime_metadata, run.native_thread_id, run.native_turn_id);
  const key = displayKey ?? work;
  const ownerKey = mountKey ?? key;
  const reference = ownerKey ? undefined : run;
  const owner = useMemo(() => ({ account, sessionId, ownerKey, reference }), [account, sessionId, ownerKey, reference]);
  const [openOwner, setOpenOwner] = useState<object | null>(null);
  const open = openOwner === owner;
  const hasChildHistory = Boolean(run?.native_thread_id || run?.runtime_metadata?.record?.work);
  const showMissingAcpHistory = !hasChildHistory && (invocationOnly || run?.acp_subagent_invocation === true);
  const onOutputLayout = useContext(TranscriptOutputLayout);
  const answer = useMemo(() => observedAnswer ?? (run && nativeAnswer(run, undefined)), [observedAnswer, run]);
  const answerText = answer?.text;
  const outputWork = key;
  useLayoutEffect(() => {
    if (outputWork && answerText) onOutputLayout?.();
  }, [onOutputLayout, outputWork, answerText, open]);
  if (!run) return null;

  const childStatus = invocationOnly ? "unknown" : run.status;
  const running = childStatus === "running";
  const failed = childStatus === "failed";
  const completed = childStatus === "completed";
  const unknown = childStatus === "unknown";
  const command = run.runtime_metadata?.record?.work?.kind === "command";
  const observation = run.runtime_metadata?.record?.observation;
  const exitCode = observation?.exit_code;
  const stopReason = !invocationOnly && run.stop_reason ? stopReasons[run.stop_reason] : undefined;
  const appServer = run.runtime_metadata?.native;
  const steps = invocationOnly || run.runtime_metadata?.record?.source.kind === "acp" || appServer && !work ? [] : run.steps ?? [];
  const dispatch = parentStatus === "cancelled" || run.status === "cancelled" ? "Dispatch cancelled" :
    parentStatus === "failed" || run.status === "failed" ? "Dispatch failed" :
    parentStatus === "returned" || run.status === "unknown" ? "Dispatched" : "Dispatching";
  const name = role || run.name || kind || "sub-agent";
  const task = invocationOnly || run.runtime_metadata?.record?.source.kind === "acp"
    ? prompt || run.description : run.description || prompt;
  const status = completed ? run.native_thread_id ? "helper finished" : "done" : unknown ? "unconfirmed" : childStatus;
  const known = (value: number | null | undefined): value is number => value != null && (!classic || value !== 0);
  const meta = [
    known(run.tool_uses) ? `${run.tool_uses} tool${run.tool_uses === 1 ? "" : "s"}` : "",
    known(run.tokens) ? `${formatTokens(run.tokens)} tokens` : "",
    known(run.duration_ms) ? formatDuration(run.duration_ms) : "",
  ].filter(Boolean);

  return (
    <div
      data-helper-work={outputWork}
      className={`subagent-card subagent-${childStatus} rounded-lg ${helperAnswerCardWidthClass} py-2 ${
        failed
          ? "border-destructive/40 bg-destructive/5"
          : running
            ? "border-primary-100 bg-primary-50/50"
            : "border-gray-300 bg-gray-50"
      }`}
    >
      <button
        type="button"
        className={`subagent-summary-row flex w-full ${classic ? "" : "flex-wrap"} items-center gap-2 text-left text-[12.5px]`}
        onClick={() => setOpenOwner(open ? null : owner)}
        aria-expanded={open}
        title={open ? "Hide what it's doing" : "See what it's doing"}
      >
        {running ? (
          <span className="subagent-spinner inline-block size-3 shrink-0 animate-spin rounded-full border-2 border-primary/30 border-t-primary" />
        ) : failed ? (
          <IconAlertTriangle size={14} className="shrink-0 text-destructive" />
        ) : completed ? (
          <IconCircleCheck size={14} className="shrink-0 text-success" />
        ) : unknown ? (
          <IconHelpCircle size={14} className="shrink-0 text-gray-700" />
        ) : (
          <IconPlayerStop size={14} className="shrink-0 text-gray-700" />
        )}
        {command ? <IconTerminal2 size={13} className="shrink-0 text-gray-700" /> :
          <IconUsersGroup size={13} className="shrink-0 text-gray-700" />}
        <span className={`subagent-name ${classic ? "shrink-0" : "max-w-full truncate"} font-semibold text-gray-900`} title={name}>
          {name}
        </span>
        {command && run.description && <code className="truncate text-gray-700" title={run.description}>
          {run.description}
        </code>}
        {classic && <span className="subagent-description truncate text-gray-700">
          {running ? run.description || "working" : status}
        </span>}
        {!classic && !command && task && (
          <span className="subagent-description min-w-0 flex-auto truncate text-gray-700">
            {task}
          </span>
        )}
        {!classic && <span className="subagent-status shrink-0 font-medium text-gray-700">
          {command ? (exitCode != null ? `Exit code ${exitCode}` : "Result unknown") :
            invocationOnly ? `${dispatch} · Child unconfirmed` : status}
        </span>}
        {meta.length > 0 && (
          <span className="subagent-meta ml-auto shrink-0 font-mono text-[10.5px] text-gray-700">
            {meta.join(" · ")}
          </span>
        )}
        <span className="shrink-0 text-gray-600">
          {open ? <IconChevronDown size={13} /> : <IconChevronRight size={13} />}
        </span>
      </button>

      {!command && parentStatus && !invocationOnly && run.runtime_metadata?.record?.source.kind !== "acp" &&
        (classic || open || parentStatus === "failed") && <p className="mt-1 text-xs text-gray-700">
        Parent call: {parentStatus} · Child work: {unknown ? "unconfirmed" : childStatus}
      </p>}
      {open && run.native_turn_id && <p className="mt-1 font-mono text-[10px] text-gray-600">Turn {run.native_turn_id.slice(0, 8)}</p>}
      {command && observation?.observation_status === "closed" && unknown && <p className="mt-1 text-xs text-gray-700">
        Command observation closed.
      </p>}

      {stopReason && (
        <p className="subagent-stop-reason mt-1 text-[11.5px] text-gray-700">{stopReason}</p>
      )}

      {!open && answer?.text && (
        <HelperAnswerBody answer={answer} className={collapsedHelperAnswerClass} />
      )}
      {run.display_truncated && <p className="text-xs text-muted-foreground">
        Live helper preview truncated. Only collected items have saved details.
      </p>}

      {open && (
        <div className="subagent-detail mt-2 space-y-2 border-t border-gray-300 pt-2">
          {answer?.text && (
            <div>
              <Label>{classic ? "answer" : answer.parts[0]?.final ? "Result" : "Output"}</Label>
              <HelperAnswerBody expanded answer={answer} className="subagent-summary mt-0.5 whitespace-pre-wrap break-words text-[12px] leading-relaxed text-gray-900" />
            </div>
          )}

          {/* What it has actually been doing. One line per step, newest last
            * — the thing a spinner and a token count can't tell you. */}
          {!command && steps.length > 0 && (
            <div>
              <Label>
                {running && "doing now · "}{steps.length} {steps.length === 1 ? "step" : "steps"}
              </Label>
              <ol className="subagent-steps mt-0.5 space-y-0.5">
                {steps.map((step, i) => (
                  <li
                    key={`${i}-${step}`}
                    className={`subagent-step flex gap-1.5 text-[11.5px] leading-relaxed ${
                      running && i === steps.length - 1
                        ? "font-medium text-gray-900"
                        : "text-gray-700"
                    }`}
                  >
                    <span className="shrink-0 font-mono text-[10px] text-gray-600">
                      {i + 1}
                    </span>
                    <span className="break-words">{step}</span>
                  </li>
                ))}
              </ol>
            </div>
          )}

          {Object.entries(streaming ?? {}).filter(([, item]) => item.kind === "thinking").map(([key, item]) =>
            <p key={key} className="whitespace-pre-wrap break-words text-xs" aria-label="Helper reasoning">{item.content}</p>)}
          {parentStatus && !command && run.runtime_metadata?.record?.source.kind === "acp" &&
            <p className="text-xs text-gray-700">Parent call: {parentStatus}</p>}
          {kind && <div><Label>Assistant type</Label><p className="break-words text-xs">{kind}</p></div>}
          {appServer && run.agent_path && <div>
            <Label>Agent path</Label><code className="break-all text-xs">{run.agent_path}</code>
          </div>}
          {invocationOnly && run.tool_use_id && <p className="break-all font-mono text-xs">{run.tool_use_id}</p>}
          {prompt && (
            <div>
              <Label>{classic ? "brief" : "Original task"}</Label>
              <p className="subagent-prompt mt-0.5 whitespace-pre-wrap break-words text-[11.5px] leading-relaxed text-gray-700">
                {prompt}
              </p>
            </div>
          )}
          {hasChildHistory && <NativeSubagentDetails sessionId={sessionId} anchorSeq={detailAnchor} command={command} owner={work}
            requireNativeReference={Boolean(work && (run.runtime_metadata?.native && !run.runtime_metadata.record?.work ||
              !command && run.runtime_metadata?.record?.source.kind === "acp"))} />}
          {showMissingAcpHistory && <p className="text-xs text-gray-700">
            No saved ACP child session is linked to this invocation. Local transcript supplement is unavailable.
          </p>}
        </div>
      )}
    </div>
  );
}

/** The small caps label the expanded panel groups by. */
function Label({ children }: { children: React.ReactNode }) {
  return (
    <span className="font-mono text-[10px] uppercase tracking-[0.1em] text-gray-600">
      {children}
    </span>
  );
}

function formatTokens(n: number): string {
  return n >= 1000 ? `${(n / 1000).toFixed(1)}k` : String(n);
}

function formatDuration(ms: number): string {
  if (ms < 1000) return `${ms}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.round(ms / 60_000)}m`;
}
