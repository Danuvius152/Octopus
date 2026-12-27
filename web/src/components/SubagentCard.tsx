import { Component, Fragment, createRef, memo, useContext, useLayoutEffect, useMemo, useRef, useState } from "react";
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
import { classicHelper, helperParent, nativeAnswer, nativeCardId, nativeCardKey, nativeCardRows, nativeCardState, nativeDetailAnchor, nativeWorkKey, nativeWorkPreviews } from "../lib/nativeOutput";
import { projectToolCall, projectToolRows, readRuntimeMetadata } from "../lib/toolIdentity";
import { NativeSubagentDetails } from "./NativeSubagentDetails";
import { RestoreTranscriptPosition, TranscriptOutputLayout, collapsedHelperAnswerClass, helperAnswerCardWidthClass } from "./chatOutputVisibility";
import { useStreamingTextNode } from "../hooks/useStreamingTextNode";
import { helperBrief, shortTaskTitle, shortToolAction } from "./toolResultPresentation";
import { ToolRecord } from "./ToolRecord";
import { TranscriptExpansion, useTranscriptExpansion } from "./transcriptExpansion";

function recentActivity(rows: Message[], run?: SubagentRun, rollout = false) {
  const tools = projectToolRows(rows).filter(row => row.type === "tool_use" || row.type === "tool_result");
  const calls = tools.map(row => ({ ...shortToolAction(row), row }));
  const errors = calls.filter(call => call.outcome && call.result?.seq !== undefined && !call.result.identity_unavailable);
  // Rollout descriptions are progress events. A snapshot can retain the
  // current event without the step trail accumulated on the live stream.
  const categories = run?.steps?.length ? run.steps : rollout && run?.description ? [run.description] : [];
  const steps = calls.length ? calls.slice(-3).map(call => call.label) : categories.slice(-3);
  const last = calls.reduce((previous, call) => {
    const seq = call.result?.seq ?? call.row.seq ?? -1;
    return seq > previous.seq ? { seq, label: call.label } : previous;
  }, { seq: -1, label: steps.at(-1) });
  const observation = run?.runtime_metadata?.record?.observation;
  const limited = run?.display_truncated || observation?.truncated || observation?.coverage === "partial" ||
    categories.length > calls.length || (run?.tool_uses ?? 0) > calls.length ||
    calls.some(({ row, outcome, result }) => row.identity_unavailable || row.type === "tool_result" ||
      outcome && (result?.seq === undefined || result.identity_unavailable));
  return { steps, latest: last.label, errors, limited };
}

function ActivityErrors({ sessionId, errors }: Pick<ReturnType<typeof recentActivity>, "errors"> & { sessionId: string }) {
  const [open, setOpen] = useState(false);
  if (!errors.length) return null;
  return <>
    <button type="button" className="subagent-action text-destructive" aria-expanded={open}
      onClick={() => setOpen(!open)}>View error</button>
    {open && errors.map(({ row, result, label }) => result && <div key={result.seq}>
      <p className="text-xs">{label} · #{result.seq}</p>
      <ToolRecord sessionId={sessionId} message={row} />
    </div>)}
  </>;
}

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
  // Claude's progress description can change with every step. The associated
  // launch keeps the task title even after the step trail has been trimmed.
  const description = parent?.tool_name === "Task" || parent?.tool_name === "Agent"
    ? parent.tool_input?.description : labels?.task;
  // Transcript projection can reconstruct a row on every append. Pass only
  // the facts that bind the card, leaving its body to the work subscription.
  return <ObservedCard sessionId={sessionId} id={id} reference={reference} boundWork={boundWork}
    parentStatus={parentStatus} brief={brief} task={typeof description === "string" ? description.trim() : undefined}
    role={labels?.role} kind={labels?.kind} invocation={row?.acp_subagent_invocation === true}
    acp={parent?.runtime_metadata?.record?.source.kind === "acp"}
    parentTool={parent?.tool_name}
    verified={Boolean(readRuntimeMetadata(row?.runtime_metadata))} mount={row?.helper_mount_key} />;
}

const ObservedCard = memo(function ObservedCard({
  sessionId, id, reference, boundWork, parentStatus, brief, task, role, kind, acp, parentTool, invocation, verified, mount,
}: {
  sessionId: string; id?: string; reference?: string; boundWork?: string; parentStatus?: string; brief?: string;
  acp: boolean; parentTool?: string; invocation: boolean; verified: boolean; mount?: string;
  role?: string; kind?: string; task?: string;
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
  const source = saved?.runtime_metadata?.native;
  const parentOnly = source && source.thread_id === saved?.parent_thread_id &&
    saved?.native_thread_id && !saved.native_turn_id;
  const invocationOnly = invocation || !work && (acp || Boolean(parentOnly));
  const rollout = parentTool?.startsWith("subagent:") === true && !source && !saved?.runtime_metadata?.record;
  const activity = useMemo(() => recentActivity(work ? messages : [], saved, rollout), [messages, saved, work, rollout]);
  // The opener can be outside the saved window. Keep the original compact
  // layout unless the work or its parent identifies a different presentation.
  const classic = !acp && !invocation && classicHelper(saved, parentTool);
  const displayKey = verified ? reference : work;
  const answer = useMemo(() => saved && !invocationOnly ? nativeAnswer(saved, streaming, messages, classic) : undefined,
    [messages, saved, streaming, classic, invocationOnly]);
  const mountKey = mount ?? displayKey;
  const livePrompt = saved?.runtime_metadata?.native &&
    (!saved.tool_call_id || saved.tool_call_id !== saved.runtime_metadata.tool_call_id) ? undefined : saved?.prompt;
  const briefTitle = (source || rollout) && (livePrompt || brief);
  return <SubagentCard key={JSON.stringify([sessionId, mountKey ?? id])}
    sessionId={sessionId} observedRun={saved} activity={activity} answer={answer} detailAnchor={anchorSeq} streaming={streaming}
    displayKey={displayKey} mountKey={mountKey} parentStatus={parentStatus} invocationOnly={invocationOnly}
    role={role} kind={kind} task={task || briefTitle || (rollout ? undefined : saved?.description)}
    prompt={livePrompt || brief || (invocationOnly ? saved?.description : undefined)} classic={classic} />;
});

type HelperAnswer = ReturnType<typeof nativeAnswer>;

function AnswerText({ text }: { text: string }) {
  const ref = useStreamingTextNode(text);
  return <span ref={ref} />;
}

interface AnswerBodyProps { answer: HelperAnswer["collapsed"]; className: string; expanded?: boolean }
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
        <span data-output-heading className="block"><Label>Observed output</Label></span>}
      <AnswerText text={part.text} />
    </Fragment>)}</p>;
  }
}

const stopReasons: Record<string, string> = {
  refusal: "Request refused",
  max_tokens: "Token limit reached",
  max_turn_requests: "Turn request limit reached",
  error: "Child session reported an error",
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
  activity,
  answer: observedAnswer,
  detailAnchor,
  streaming,
  displayKey,
  mountKey,
  parentStatus,
  invocationOnly,
  task,
  role,
  kind,
  classic,
  prompt,
}: {
  sessionId: string;
  observedRun?: SubagentRun;
  activity: ReturnType<typeof recentActivity>;
  answer?: HelperAnswer;
  detailAnchor?: number;
  streaming?: Record<string, StreamingItem>;
  displayKey?: string;
  mountKey?: string;
  parentStatus?: string;
  invocationOnly?: boolean;
  task?: string;
  role?: string;
  kind?: string;
  classic: boolean;
  prompt?: string;
}) {
  const account = useSessionStore((s) => s.accountGeneration);
  const windowId = useSessionStore((s) => s.messageWindows[sessionId]);
  const service = useSessionStore((s) => s.dispatchGeneration);
  const work = run && nativeWorkKey(run.runtime_metadata, run.native_thread_id, run.native_turn_id);
  const key = displayKey ?? work;
  const ownerKey = mountKey ?? key;
  const reference = ownerKey ? undefined : run;
  const owner = useMemo(() => ({ account, sessionId, ownerKey, reference, windowId, service }),
    [account, sessionId, ownerKey, reference, windowId, service]);
  const [open, setOpen] = useTranscriptExpansion(ownerKey && `child:${ownerKey}`, owner);
  const hasChildHistory = Boolean(run?.native_thread_id || run?.runtime_metadata?.record?.work);
  const view = useContext(TranscriptExpansion);
  const reuse = view?.reuse;
  useLayoutEffect(() => {
    if (open && ownerKey && work && detailAnchor !== undefined && !run?.runtime_metadata?.record?.work?.kind) {
      reuse?.watchHistory(`child:${ownerKey}`, work, detailAnchor);
    }
  }, [open, ownerKey, work, detailAnchor, reuse, run]);
  const [history, setHistory] = useState<{ owner: object; work: string; top: number } | undefined>(() => {
    const top = work ? reuse?.viewing.get(work)?.top : undefined;
    if (work && top !== undefined && !reuse?.needsReload(work)) return { owner, work, top };
  });
  const focusHistory = useRef(false);
  const logButton = useRef<HTMLButtonElement>(null);
  const backButton = useRef<HTMLButtonElement>(null);
  const restore = useRef<number | undefined>(undefined);
  const restorePosition = useContext(RestoreTranscriptPosition);
  const viewing = history && open && history.owner === owner && history.work === work && detailAnchor !== undefined &&
    (!reuse || reuse.viewing.has(work) && (view?.active || !reuse.needsReload(work)));
  if (history && !viewing) setHistory(undefined);
  useLayoutEffect(() => {
    if (viewing && focusHistory.current) backButton.current?.focus({ preventScroll: true });
    focusHistory.current = false;
    const button = logButton.current;
    if (restore.current !== undefined && button) {
      button.focus({ preventScroll: true });
      restorePosition?.(button, restore.current);
    }
    restore.current = undefined;
  }, [viewing, restorePosition]);
  const showMissingAcpHistory = !hasChildHistory && (invocationOnly || run?.acp_subagent_invocation === true);
  const onOutputLayout = useContext(TranscriptOutputLayout);
  const answer = open ? observedAnswer : observedAnswer?.collapsed;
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
  const steps = invocationOnly || command || appServer && !work ? [] : activity.steps;
  const dispatch = parentStatus === "cancelled" || run.status === "cancelled" ? "Dispatch cancelled" :
    parentStatus === "failed" || run.status === "failed" ? "Dispatch failed" :
    parentStatus === "returned" || run.status === "unknown" ? "Dispatched" : "Dispatching";
  const pathName = !classic && !run.runtime_metadata?.record && run.name?.startsWith("/") ? run.name : undefined;
  const pathTask = appServer && run.description?.startsWith("/") ? run.description : undefined;
  const path = run.agent_path || pathTask || pathName;
  const defaultAcp = run.runtime_metadata?.record?.source.kind === "acp" && run.name === "ACP child session";
  const name = role || (pathName ? pathName.split("/").at(-1) : !defaultAcp && run.name) || kind || "Sub-agent";
  const title = shortTaskTitle(task);
  const status = completed ? observedAnswer?.confirmed ? "Completed" : "Completed · No confirmed answer yet"
    : unknown ? "Unconfirmed" : childStatus[0].toUpperCase() + childStatus.slice(1);
  const known = (value: number | null | undefined): value is number => value != null && (!classic || value !== 0);
  const meta = [
    known(run.tool_uses) ? `${run.tool_uses} tool${run.tool_uses === 1 ? "" : "s"}` : "",
    known(run.tokens) ? `${formatTokens(run.tokens)} tokens` : "",
    known(run.duration_ms) ? formatDuration(run.duration_ms) : "",
  ].filter(Boolean);

  return (
    <div
      data-helper-work={outputWork}
      data-helper-view={viewing ? "history" : open ? "expanded" : "collapsed"}
      className={`subagent-card subagent-${childStatus} min-w-0 rounded-lg ${helperAnswerCardWidthClass} py-1 [overflow-wrap:anywhere] ${
        failed
          ? "border-destructive/40 bg-destructive/5"
          : running
            ? "border-primary-100 bg-primary-50/50"
            : "border-gray-300 bg-gray-50"
      }`}
    >
      <button
        type="button"
        className="subagent-summary-row flex w-full items-center gap-1.5 text-left text-[12.5px]"
        onClick={(event) => {
          if (open) {
            event.currentTarget.focus({ preventScroll: true });
            if (work) reuse?.viewing.delete(work);
          }
          setOpen(!open);
        }}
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
        <span className="subagent-name max-w-[25%] shrink-0 truncate font-semibold text-gray-900" title={name}>
          {name}
        </span>
        {command && run.description && <code className="truncate text-gray-700" title={run.description}>
          {run.description}
        </code>}
        {!command && title && (
          <span className="subagent-description min-w-0 flex-auto truncate text-gray-700">
            {title}
          </span>
        )}
        <span className="subagent-status ml-auto max-w-[45%] shrink-0 font-medium text-gray-700">
          {command ? (exitCode != null ? `Exit code ${exitCode}` : "Result unknown") :
            invocationOnly ? dispatch === "Dispatched" ? "Dispatched · Child unconfirmed" : dispatch : status}
        </span>
        <span className="shrink-0 text-gray-600">
          {open ? <IconChevronDown size={13} /> : <IconChevronRight size={13} />}
        </span>
      </button>

      {!command && parentStatus && !invocationOnly && run.runtime_metadata?.record?.source.kind !== "acp" &&
        (open && !viewing || parentStatus === "failed") && <p className="mt-1 text-xs text-gray-700">
        Parent call: {parentStatus} · Child work: {unknown ? "unconfirmed" : childStatus}
      </p>}
      {open && !viewing && run.native_turn_id && <p className="mt-1 font-mono text-[10px] text-gray-600">Turn {run.native_turn_id.slice(0, 8)}</p>}
      {command && observation?.observation_status === "closed" && unknown && <p className="mt-1 text-xs text-gray-700">
        Command observation closed.
      </p>}

      {stopReason && (
        <p className="subagent-stop-reason mt-1 text-[11.5px] text-gray-700">{stopReason}</p>
      )}

      {!open && running && !answer?.text && steps.length > 0 &&
        <p className="mt-1 truncate text-xs text-gray-700">{activity.latest}</p>}
      {!open && answer?.text && (
        <HelperAnswerBody answer={answer} className={collapsedHelperAnswerClass} />
      )}
      {run.display_truncated && <p className="text-xs text-muted-foreground">
        Live helper preview truncated. Only collected items have saved details.
      </p>}

      {viewing && <div className="subagent-detail mt-2 space-y-2 border-t border-gray-300 pt-2">
        <button type="button" ref={backButton} data-helper-history className="subagent-action" onClick={() => {
          restore.current = history.top;
          reuse?.viewing.delete(history.work);
          setHistory(undefined);
        }}>Back to summary</button>
        {view?.active !== false && <NativeSubagentDetails sessionId={sessionId} anchorSeq={detailAnchor} owner={work} requireNativeReference />}
      </div>}
      {open && !viewing && (
        <div className="subagent-detail mt-2 space-y-2 border-t border-gray-300 pt-2">
          {answer?.text && (
            <div>
              <Label>{answer.parts[0]?.final ? classic ? "Answer" : "Result" : "Observed output"}</Label>
              <HelperAnswerBody expanded answer={answer} className="subagent-summary mt-0.5 whitespace-pre-wrap break-words text-[12px] leading-relaxed text-gray-900" />
            </div>
          )}

          {steps.length > 0 && (
            <div>
              <Label>Recent activity</Label>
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
                    <span className="break-words">{step}</span>
                  </li>
                ))}
              </ol>
            </div>
          )}

          {!command && !invocationOnly && <ActivityErrors sessionId={sessionId} errors={activity.errors} />}
          {!command && !invocationOnly && activity.limited && <p className="text-xs">Limited recorded history</p>}
          {meta.length > 0 && <p className="subagent-meta font-mono text-xs text-gray-700">{meta.join(" · ")}</p>}
          {Object.entries(streaming ?? {}).filter(([, item]) => item.kind === "thinking").map(([key, item]) =>
            <p key={key} className="whitespace-pre-wrap break-words text-xs" aria-label="Helper reasoning">{item.content}</p>)}
          {parentStatus && !command && run.runtime_metadata?.record?.source.kind === "acp" &&
            <p className="text-xs text-gray-700">Parent call: {parentStatus}</p>}
          {kind && <div><Label>Assistant type</Label><p className="break-words text-xs">{kind}</p></div>}
          {path && <div>
            <Label>Agent path</Label><code className="break-all text-xs">{path}</code>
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
          {command && <NativeSubagentDetails sessionId={sessionId} anchorSeq={detailAnchor} command owner={work} />}
          {!command && !invocationOnly && hasChildHistory && (work && detailAnchor !== undefined ?
            <button type="button" ref={logButton} data-helper-history className="subagent-action" onClick={(event) => {
              const top = event.currentTarget.getBoundingClientRect().top;
              reuse?.viewing.set(work, { top });
              focusHistory.current = true;
              setHistory({ owner, work, top });
            }}>{reuse?.needsReload(work) ? "Reload saved log" : "View saved log"}</button> :
            <p className="text-xs">No saved reference is available for this helper yet.</p>)}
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
