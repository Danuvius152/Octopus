/**
 * Live status chip for a cross-turn background task.
 *
 * Rendered inside ToolUseBlock when the tool is `mcp__bg__run`. The
 * tool_use itself shows the model's request (command + description);
 * the chip shows the LIVE state (running spinner, completed/failed
 * badge, exit code, last-line output preview) and exposes a Cancel
 * button while the task is running.
 *
 * Store observations carry status and a bounded preview. The open card
 * owns its saved stdout/stderr read and can reuse a confirmed terminal body.
 */

import { useCallback, useContext, useEffect, useLayoutEffect, useRef, useState } from "react";
import {
  IconCheck,
  IconChevronDown,
  IconChevronRight,
  IconExclamationCircle,
  IconHandStop,
  IconLoader2,
  IconX,
} from "@tabler/icons-react";

import { bgTaskPreviewText, useSessionStore, type BgTask } from "../stores/sessionStore";
import { cn } from "../lib/utils";
import { observeBgTaskCard, observeBgTaskOutput, observeSessionAuxiliary } from "../lib/hydrateSession";
import { bgTaskOutputLine, cachedBgTaskOutput } from "../lib/bgTaskOutput";
import { useTaskControl } from "../hooks/useTaskControl";
import { TranscriptOutputLayout } from "./chatOutputVisibility";
import { TaskControlFeedback, TaskRefreshButton } from "./TaskControlFeedback";
import { bgTaskCardClass, bgTaskOutputClass, bgTaskStopDescription, bgTaskSummaryClass, bgTaskSummaryDetails } from "./bgTaskSummary";

interface Props {
  sessionId: string;
  taskId: string;
}

const STATUS_LABEL: Record<BgTask["status"], string> = {
  pending: "queued",
  running: "running",
  completed: "completed",
  failed: "failed",
  cancelled: "cancelled",
  interrupted: "interrupted",
};

function StatusIcon({ status }: { status: BgTask["status"] }) {
  if (status === "running" || status === "pending") {
    return <IconLoader2 size={14} className="animate-spin text-primary" />;
  }
  if (status === "completed") {
    return <IconCheck size={14} className="text-green-700" />;
  }
  if (status === "cancelled" || status === "interrupted") {
    return <IconHandStop size={14} className="text-muted-foreground" />;
  }
  return <IconExclamationCircle size={14} className="text-destructive" />;
}

function isRunning(task: Pick<BgTask, "status">): boolean {
  return task.status === "running" || task.status === "pending";
}

export function BgTaskChip({ sessionId, taskId }: Props) {
  const token = useSessionStore((s) => s.token);
  const account = useSessionStore((s) => s.accountGeneration);
  const generation = useSessionStore((s) => s.dispatchGeneration);
  const task = useSessionStore((s) =>
    (s.bgTasks[sessionId] || []).find((t) => t.id === taskId)
  );
  const failure = useSessionStore((s) => s.bgTaskReadFailures[sessionId]?.get(taskId));
  const control = useTaskControl(sessionId, JSON.stringify([taskId, task?.started_at]), (s) =>
    !!s.bgTasks[sessionId]?.some((row) => row.id === taskId && row.started_at === task?.started_at && !isRunning(row)));
  const recheck = control.cancellation || control.controlError;
  const refresh = (recheck || failure) && <TaskRefreshButton control={control}
    label={recheck ? "Refresh status" : "Retry task summary"}
    onRefresh={() => void control.refresh(() => observeSessionAuxiliary(sessionId, taskId))} />;

  useEffect(() => observeBgTaskCard(sessionId, taskId), [sessionId, taskId, token, account, generation]);

  if (!task) {
    return (
      <div className={cn(bgTaskCardClass, "border-border bg-muted/40 text-muted-foreground")}>
        <div className="flex h-8 items-center gap-2 px-2.5 text-xs">
          {failure ? <IconExclamationCircle size={12} /> : <IconLoader2 size={12} className="animate-spin" />}
          <span className="flex-1 truncate">{failure ? "Background task" : `Loading bg task ${taskId}…`}</span>
          {refresh}
        </div>
        <SummaryLine taskId={taskId} failure={failure} />
      </div>
    );
  }
  return <BgTaskCard key={JSON.stringify([account, generation, sessionId, taskId, task.started_at])}
    task={task} failure={failure} control={control} refresh={refresh} />;
}

function SummaryFailure({ message }: { message: string }) {
  const [expanded, setExpanded] = useState(false);
  return <div role="alert" className="min-w-1/2 flex-1">
    <button type="button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}
      className="flex min-h-6 w-full items-center gap-1 text-left hover:text-foreground">
      {expanded ? <IconChevronDown size={12} className="shrink-0" /> : <IconChevronRight size={12} className="shrink-0" />}
      <span className={expanded ? "min-w-0 whitespace-pre-wrap [overflow-wrap:anywhere]" : "truncate"}>{message}</span>
    </button>
  </div>;
}

function SummaryLine({ task, taskId, failure }: { task?: BgTask; taskId: string; failure?: string }) {
  const preview = task?.output_preview;
  const output = failure ? "" : bgTaskOutputLine(preview);
  const text = preview === undefined ? "Output preview not read" :
    output || (task?.has_output ? "Output available" : "No saved output");
  const onOutputLayout = useContext(TranscriptOutputLayout);
  useLayoutEffect(() => {
    if (output) onOutputLayout?.();
  }, [onOutputLayout, output, taskId]);
  return (
    <div className={cn(bgTaskSummaryClass, failure && "h-auto min-h-7")}>
      {failure ? <SummaryFailure key={failure} message={failure} /> :
        <span className={bgTaskOutputClass} title={text} data-bg-output={output ? taskId : undefined}>{text}</span>}
      {bgTaskSummaryDetails(task, !!failure).map(({ key, className, title, text }) =>
        <span key={key} className={className} title={title}>{text}</span>)}
    </div>
  );
}

function BgTaskCard({ task, failure, control, refresh }: {
  task: BgTask; failure?: string; control: ReturnType<typeof useTaskControl>; refresh: React.ReactNode;
}) {
  const sessionId = task.session_id, taskId = task.id;
  const [expanded, setExpanded] = useState(false);
  const running = isRunning(task);

  const cancel = () => control.cancel(
    `${window.location.origin}/api/sessions/${encodeURIComponent(sessionId)}/bg-tasks/${encodeURIComponent(taskId)}/cancel`, { taskId });

  const headerStyle: Record<BgTask["status"], string> = {
    pending: "border-border bg-muted/40",
    running: "border-primary/40 bg-primary/5",
    completed: "border-green-700/40 bg-green-50",
    failed: "border-destructive/40 bg-destructive/5",
    cancelled: "border-border bg-muted/40",
    interrupted: "border-border bg-muted/40",
  };

  const stopReason = bgTaskStopDescription(task);
  const idleLimit = task.idle_timeout_seconds == null
    ? "unknown" : task.idle_timeout_seconds === 0 ? "disabled" : `${task.idle_timeout_seconds}s`;
  const totalLimit = task.timeout_seconds == null ? "unknown" : `${task.timeout_seconds}s`;

  return (
    <div
      className={cn(
        bgTaskCardClass,
        headerStyle[task.status]
      )}
    >
      <div className="flex h-8 items-center gap-2 px-2.5 text-xs">
        {/* The expand-toggle is its own button — siblings (exit-code
         * badge, cancel button) live outside so we don't nest <button>
         * inside <button>, which is invalid HTML and breaks a11y. */}
        <button
          type="button"
          onClick={() => setExpanded((view) => !view)}
          className="flex flex-1 min-w-0 items-center gap-2 text-left hover:bg-accent/40 -mx-1 px-1 py-0.5 rounded transition-colors"
          aria-expanded={expanded}
          aria-label={expanded ? "Collapse bg task" : "Expand bg task"}
        >
          <span className="text-muted-foreground shrink-0">
            {expanded ? <IconChevronDown size={12} /> : <IconChevronRight size={12} />}
          </span>
          <StatusIcon status={task.status} />
          <span className="font-semibold uppercase tracking-wider text-[10px] shrink-0">
            bg · {STATUS_LABEL[task.status]}
          </span>
          {task.description && (
            <span className="truncate text-foreground">{task.description}</span>
          )}
          {!task.description && (
            <code className="truncate font-mono text-muted-foreground">
              {task.command}
            </code>
          )}
        </button>
        {task.exit_code != null && task.exit_code !== 0 && (
          <span className="shrink-0 rounded bg-destructive/10 px-1.5 py-0.5 text-[10px] font-mono text-destructive">
            exit {task.exit_code}
          </span>
        )}
        {refresh}
        {running && (
          <button
            type="button"
            onClick={cancel}
            disabled={control.pending}
            className="shrink-0 inline-flex items-center gap-1 rounded border border-border bg-card px-1.5 py-0.5 text-[10px] text-muted-foreground hover:text-foreground hover:border-destructive/50 transition-colors disabled:opacity-50"
            title="Cancel this background task"
          >
            <IconX size={10} />
            Cancel
          </button>
        )}
      </div>
      <TaskControlFeedback control={control} summaryOwnsReadError />
      {expanded && stopReason && (
        <div className="border-t border-border/60 px-3 py-1 text-[11px] text-muted-foreground">
          {stopReason}
        </div>
      )}
      {expanded && task.delivery_disposition && (
        <div className="border-t border-border/60 px-3 py-1 text-[11px] text-muted-foreground">
          <span>{task.delivery_disposition === "unknown"
            ? "Return admission unconfirmed" : "Automatic return stopped"}</span>
          {task.delivery_error && <div>{task.delivery_error}</div>}
        </div>
      )}
      {(!expanded || failure) && <SummaryLine task={expanded ? undefined : task} taskId={taskId} failure={failure} />}
      {expanded && (
        <div className="border-t border-border/60 bg-card/60 px-3 py-2 space-y-2">
          <div className="text-[11px] text-muted-foreground">
            Idle timeout: {idleLimit} · Total timeout: {totalLimit}
          </div>
          {!stopReason && task.status !== "running" && task.status !== "pending"
            && task.status !== "completed" && (
            <div className="text-[11px] text-muted-foreground">Stop reason not recorded</div>
          )}
        </div>
      )}
      {expanded && <SavedBgOutput task={task} />}
    </div>
  );
}

function SavedBgOutput({ task }: { task: BgTask }) {
  const [detail, setDetail] = useState(() => cachedBgTaskOutput(task));
  const [phase, setPhase] = useState<"loading" | "ready" | "failed">(detail ? "ready" : "loading");
  const activeRead = useRef<ReturnType<typeof observeBgTaskOutput> | null>(null);
  const { session_id: sessionId, id: taskId, started_at: startedAt } = task;

  const readOutput = useCallback(() => {
    const current = useSessionStore.getState().bgTasks[sessionId]?.find((row) => row.id === taskId);
    if (!current || current.started_at !== startedAt) return;
    activeRead.current?.cancel();
    const read = observeBgTaskOutput(current);
    activeRead.current = read;
    const settle = (output?: Awaited<typeof read.done>) => {
      if (activeRead.current !== read) return;
      activeRead.current = null;
      const accepted = read.current() ? output : undefined;
      setPhase(accepted ? "ready" : "failed");
      if (accepted) setDetail((previous) => previous && !isRunning(previous) && isRunning(accepted) ? previous : accepted);
    };
    void read.done.then(settle, () => settle());
  }, [sessionId, taskId, startedAt]);

  useEffect(() => {
    if (!cachedBgTaskOutput({ session_id: sessionId, id: taskId, started_at: startedAt })) readOutput();
    return () => {
      activeRead.current?.cancel();
      activeRead.current = null;
    };
  }, [readOutput, sessionId, taskId, startedAt]);

  const diagnostic = detail?.delivery_error;
  const preview = diagnostic && bgTaskPreviewText(diagnostic, 160);
  const additionalDiagnostic = diagnostic && diagnostic !== preview && preview === task.delivery_error &&
    detail?.delivery_disposition === task.delivery_disposition ? diagnostic : null;
  return (
    <div className="space-y-2 bg-card/60 px-3 pb-2 text-[11px] text-muted-foreground">
      <div className="flex items-center justify-between gap-2">
        <span>{detail?.truncated ? "Saved output (truncated)" : "Saved output"}</span>
        <button type="button" className="shrink-0 underline" onClick={() => {
          setPhase("loading");
          readOutput();
        }}>Refresh output</button>
      </div>
      {phase === "loading" && <p role="status">Loading saved output…</p>}
      {phase === "failed" && <p role="alert">Could not load saved output.</p>}
      {detail && (
        <>
          <div><strong>command</strong>{" "}<code className="break-words font-mono">{detail.command}</code></div>
          {additionalDiagnostic && <details>
            <summary>Return diagnostic from the saved read</summary>
            <div className="whitespace-pre-wrap break-words">{additionalDiagnostic}</div>
          </details>}
          {(["stdout", "stderr"] as const).map((stream) => detail[stream] && (
            <div key={stream} className={stream === "stderr" ? "text-destructive" : undefined}>
              <div className="mb-1 text-[10px] font-semibold uppercase tracking-wider">{stream}</div>
              <pre className="m-0 max-h-64 overflow-auto whitespace-pre-wrap break-words rounded bg-muted/40 px-2 py-1.5 font-mono">{detail[stream]}</pre>
            </div>
          ))}
          {!detail.stdout && !detail.stderr && <p>{isRunning(detail) ? "No saved output yet" : "No saved output"}</p>}
        </>
      )}
    </div>
  );
}
