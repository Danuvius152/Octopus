import { AttemptActivityNote } from "./AttemptActivityNote";
import { memo, useMemo, useState, type ReactNode } from "react";
import {
  IconChevronDown,
  IconChevronRight,
  IconTool,
  IconFile,
  IconArrowBarToRight,
  IconGitFork,
  IconRobot,
  IconHelpCircle,
} from "@tabler/icons-react";
import Markdown, { type Components } from "react-markdown";
import "katex/dist/katex.min.css";
import {
  useSessionStore,
  type AttachmentMetadata,
  type Message,
} from "../stores/sessionStore";
import { BgTaskChip } from "./BgTaskChip";
import { AcpCompactionSummary } from "./AcpCompactionSummary";
import {
  AgentDelegationEventCard,
  parseDelegationEvent,
} from "./AgentDelegationEventCard";
import { AgentDelegationRequestCard } from "./AgentDelegationRequestCard";
import { NativeSubagentCard } from "./SubagentCard";
import { useStreamingTextNode } from "../hooks/useStreamingTextNode";
import { projectToolCall } from "../lib/toolIdentity";
import { questionClosure } from "../lib/questionPresentation";
import { backgroundResultMessage, requestSource } from "../lib/injectedTurns";
import { MessageDetails, SavedMessageRecord } from "./MessageDetails";
import { versionedToolOrigin, withFullToolRecord } from "../lib/versionedTool";
import { SavedToolUpdates } from "./SavedToolUpdates";
import { CopiedManagedReturnStatus, ManagedReturnStatus } from "./ManagedReturnStatus";
import { ToolInputDetails } from "./ToolInputDetails";
import { effectiveToolInput } from "../lib/messagePresentation";
import { nativeCardKey, nativeCardMountKey, parentHelperKey, unnamedReceipt } from "../lib/nativeOutput";
import { chatRehypePlugins, chatRemarkPlugins } from "./chatMarkdown";
import { markdownImageOptions } from "./MarkdownImage";
import { chatLinkUrl } from "../lib/fileReference";
import { ChatLink } from "./MarkdownFileLink";
import type { ConversationHandoffSelection } from "../lib/conversationHandoff";
import { acpToolKind, collaborationLabel, foldedSuccess, toolResultPresentation, usesSavedAcpOutput } from "./toolResultPresentation";
import { ToolResultBlock } from "./ToolResultBlock";

// Store and composer updates still render the card's controls and attribution.
// Only unchanged completed prose skips the synchronous Markdown pipeline.
const CompletedMarkdown = memo(function CompletedMarkdown({ source, sessionId }: { source: string; sessionId: string }) {
  const components = useMemo<Components>(() => ({
    ...markdownImageOptions.components,
    a: (props) => <ChatLink {...props} sessionId={sessionId} />,
  }), [sessionId]);
  return <Markdown remarkPlugins={chatRemarkPlugins} rehypePlugins={chatRehypePlugins}
    {...markdownImageOptions} components={components} urlTransform={chatLinkUrl}>
    {source}
  </Markdown>;
});

import { normalizeMessage, presentOutcome, resumeEvidenceLabels } from "../lib/turnOutcome";
import { acpFormReplyNotices } from "../lib/acpForms";

function hasAsyncQuestions(value: unknown): boolean {
  if (!value || typeof value !== "object" || !("type" in value) || value.type !== "agentMessage" ||
      !("questions" in value) || !Array.isArray(value.questions) || !value.questions.length) return false;
  return value.questions.every((question: unknown) => question !== null && typeof question === "object" &&
    "title" in question && typeof question.title === "string" && question.title.trim().length > 0);
}

interface MessageBubbleProps {
  message: Message;
  sessionId: string;
  // Name + avatar of the agent that owns this session, used to label
  // assistant turns. Falls back to a harness-neutral "Assistant" when the
  // session has no owning agent.
  agentName?: string;
  agentAvatar?: string | null;
  // Render the body as plain text instead of markdown. Used for text that is
  // still streaming (inline-steering.md §12): re-parsing a growing string
  // through remark-gfm + remark-math on every 50ms flush is O(n²) work on a
  // long answer and janks the main thread, and half-written markdown (an
  // unclosed code fence, a lone table row) renders broken while it arrives.
  // The completed block that replaces it renders as markdown normally.
  plain?: boolean;
  // "Fork from here" affordance (session-rewind.md §6.1): rendered on
  // user messages when set + the message has a known seq. Called with the
  // rewind target seq.
  onFork?: (seq: number) => void;
  onRestoreInput?: (message: Message) => void;
  onStartNewConversation?: (selection: ConversationHandoffSelection) => void;
  restoreInputDisabled?: boolean;
  formPrompts?: ReadonlyMap<string, string>;
}

function OutcomeResult({ message, onRestoreInput, restoreInputDisabled, formPrompts }: Pick<MessageBubbleProps,
  "message" | "onRestoreInput" | "restoreInputDisabled" | "formPrompts">) {
  const { outcome, label, primary, supplement, answerUnavailable, showFailure } = presentOutcome(message);
  const rejected = message.tool_input?.rejected_input as { attachment_ids?: unknown } | undefined;
  const hasFiles = Array.isArray(rejected?.attachment_ids) && rejected.attachment_ids.length > 0;
  const formReplies = acpFormReplyNotices(message.tool_input?.native_response_evidence);
  return <div className="msg msg-system flex flex-col items-center gap-1 py-1">
    <span className={`result-badge rounded-full px-3 py-1 font-mono text-[11px] uppercase tracking-wider ${
      showFailure ? "bg-danger-bg text-destructive" : "bg-gray-100 text-gray-700"
    }`}>
      {label}{message.cost != null ? ` · $${message.cost.toFixed(4)}` : ""}
    </span>
    {primary && <div className="max-w-[85%] whitespace-pre-wrap break-words text-sm">{primary}</div>}
    <AttemptActivityNote activity={outcome.activity} />
    {answerUnavailable && <div className="text-sm text-muted-foreground">The reply is unavailable.</div>}
    {supplement && <div className="text-sm text-muted-foreground">{supplement}</div>}
    {message.tool_input?.form_replies_deferred === true && <p className="text-sm text-muted-foreground">
      Open the full message to see Antigravity form replies.
    </p>}
    {formReplies.length > 0 && <ul aria-label="Antigravity form replies" className="max-w-[85%] space-y-2 text-sm">
      {formReplies.map(({ key, questionId, reason, delivery, savedChoice }) => {
        const prompt = questionId ? formPrompts?.get(questionId) : undefined;
        return <li key={key} className="rounded border border-border p-2">
          <p className="truncate font-medium" title={prompt}>{prompt ?? "Antigravity form"}</p>
          {reason && <p>{reason}</p>}
          {savedChoice && <p>{savedChoice}</p>}
          <p>{delivery}</p>
        </li>;
      })}
    </ul>}
    {rejected && onRestoreInput &&
      <button type="button" className="text-sm text-primary underline" disabled={restoreInputDisabled}
        onClick={() => onRestoreInput(message)}>{hasFiles ? "Restore draft and re-upload files" : "Restore draft"}</button>}
  </div>;
}

function RecoveryMessage({ message, onStartNewConversation }: Pick<MessageBubbleProps, "message" | "onStartNewConversation">) {
  const recovery = normalizeMessage(message).recovery!;
  if (recovery.code === "resume_tools_restricted") {
    return <div role="status" className="msg msg-recovery rounded-lg border border-border px-3 py-2 text-sm">
      <p>{recovery.message}</p>
      {recovery.blocking_request_id && <p className="break-all">Earlier request: <code>{recovery.blocking_request_id}</code></p>}
      {recovery.blocking_attempt_id && <p className="break-all">Earlier attempt: <code>{recovery.blocking_attempt_id}</code></p>}
      {!!recovery.missing_evidence?.length && (
        <p>Missing evidence: {recovery.missing_evidence.map(kind => resumeEvidenceLabels[kind]).join(", ")}</p>
      )}
      {onStartNewConversation && (
        <button type="button" className="mt-1 text-primary underline" onClick={() => onStartNewConversation({
          request_id: recovery.blocking_request_id, attempt_id: recovery.blocking_attempt_id,
        })}>
          New chat in this directory
        </button>
      )}
    </div>;
  }
  return <details className="msg msg-recovery rounded-lg border border-border px-3 py-2 text-xs text-muted-foreground">
    <summary className="cursor-pointer">
      {recovery.phase === "retrying" ? "Recovering" : recovery.phase === "recovered" ? "Recovered" : "Backend notification"}
      {recovery.attempt != null && recovery.maximum != null ? ` · attempt ${recovery.attempt}/${recovery.maximum}` : ""}
    </summary>
    <div className="mt-2 whitespace-pre-wrap break-words">{recovery.message}</div>
    <AttemptActivityNote activity={recovery.activity} />
  </details>;
}

function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function AttachmentList({
  attachments,
  sessionId,
}: {
  attachments: AttachmentMetadata[];
  sessionId: string;
}) {
  const token = useSessionStore((s) => s.token);
  return (
    <div className="msg-attachments mt-2 flex flex-wrap gap-2">
      {attachments.map((a) => {
        // Token is appended as a query param because <img src> and
        // <a download> can't carry custom headers. Same auth value as the
        // bearer header — the server accepts either.
        const url = `${window.location.origin}/api/sessions/${encodeURIComponent(
          sessionId
        )}/attachments/${encodeURIComponent(a.id)}?token=${encodeURIComponent(token)}`;
        const isImage = a.mime_type.startsWith("image/");
        if (isImage) {
          return (
            <a
              key={a.id}
              href={url}
              target="_blank"
              rel="noreferrer"
              className="attachment-thumb relative block aspect-[8/5] w-64 max-w-full shrink-0 overflow-hidden rounded-md border border-border bg-muted/40 transition-colors hover:border-primary/60"
              title={`${a.filename} (${formatBytes(a.size)})`}
            >
              <img
                src={url}
                alt={a.filename}
                className="absolute inset-0 size-full object-contain"
              />
            </a>
          );
        }
        return (
          <a
            key={a.id}
            href={url}
            download={a.filename}
            target="_blank"
            rel="noreferrer"
            className="attachment-chip inline-flex items-center gap-2 rounded-md border border-border bg-muted/40 px-2.5 py-1.5 text-xs text-foreground hover:border-primary/60 transition-colors"
          >
            <IconFile size={14} className="text-muted-foreground shrink-0" />
            <span className="font-medium truncate max-w-[12rem]">{a.filename}</span>
            <span className="text-muted-foreground">{formatBytes(a.size)}</span>
          </a>
        );
      })}
    </div>
  );
}

const noToolSettlement: Message = { role: "tool", type: "tool_result" };

function AssistantActivity({ message, sessionId }: { message: Message; sessionId: string }) {
  const [open, setOpen] = useState(false);
  const rows = message.helper_activity;
  // Use the same keyed reader before and after the original call arrives.
  // Until then the standalone result toggle owns the future group's state.
  return <div className={rows ? "text-xs text-muted-foreground" : undefined}>
    {rows && <button type="button" className="assistant-activity-toggle flex items-center gap-1 rounded px-2 py-1 hover:bg-accent"
      aria-expanded={open} onClick={() => setOpen(!open)}>
      {open ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
      Assistant activity · {rows.length} {rows.length === 1 ? "record" : "records"}
    </button>}
    {(!rows || open) && <div className={rows ? "space-y-1 pl-3" : undefined}>{(rows ?? [message]).map(row =>
      <div key={row.seq} data-activity-seq={row.seq}>
        <MessageRecord message={row} sessionId={sessionId} onResultToggle={rows ? undefined : setOpen} />
      </div>
    )}</div>}
  </div>;
}

export function MessageBubble(props: MessageBubbleProps) {
  const activity = props.message.helper_activity || (!props.message.is_error && unnamedReceipt(props.message));
  return <>
    {activity ? <AssistantActivity message={props.message} sessionId={props.sessionId} /> : <MessageRecord {...props} />}
    {props.message.helper_cards?.map((row) => <NativeSubagentCard key={nativeCardKey(row)}
      sessionId={props.sessionId} row={row} parent={props.message} />)}
  </>;
}

function MessageRecord(props: MessageBubbleProps & { onResultToggle?: (open: boolean) => void }) {
  if (props.message.type === "native_compaction") {
    return props.message.compactionView ? <div className="msg msg-system py-1 text-sm text-muted-foreground">
      <AcpCompactionSummary sessionId={props.sessionId} view={props.message.compactionView} />
    </div> : null;
  }
  const work = props.message.type === "native_subagent" ? nativeCardMountKey(props.message) : undefined;
  const call = props.message.type === "tool_use" || props.message.type === "tool_result"
    ? versionedToolOrigin(props.message.runtime_metadata) : undefined;
  return <SavedToolUpdates key={JSON.stringify([props.sessionId, work ?? call ?? props.message.seq,
    work ? "native" : call ? "tool" : props.message.detail_ref])} sessionId={props.sessionId} message={props.message}>
    {(projected, updates) => <MessageDetails sessionId={props.sessionId} message={projected}
      toolRecord={projected.tool_records?.find((row) => row.seq === projected.seq)}
      expandWithMessage={projected.type === "tool_use" || projected.type === "tool_result"}>{(message, loadDetail) => {
        if (message !== projected && (message.type === "native_subagent" || projected.identity_unavailable)) {
          return <SavedMessageRecord message={message} label={projected.identity_unavailable ? "Full saved message record" : "Full saved helper record"} />;
        }
        let visible = message === projected ? normalizeMessage(message) : withFullToolRecord(projected, normalizeMessage(message));
        // A full old exec receipt also lacks the action recovered from its opener.
        if (message !== projected && unnamedReceipt(visible) && collaborationLabel(projected) &&
            parentHelperKey(visible.runtime_metadata) === parentHelperKey(projected.runtime_metadata)) {
          visible = { ...visible, tool_name: projected.tool_name };
        }
        if (!visible.tool_records && !visible.tool_output_message) return <>
          <MessageBody {...props} message={visible} onExpand={loadDetail} updates={updates} />
          {visible.type === "tool_use" && <ToolReceiptControls message={visible} sessionId={props.sessionId} />}
        </>;
        const result = visible.tool_output_message ?? (visible.type === "tool_result" ? visible : undefined);
        return <MessageDetails sessionId={props.sessionId} message={result ?? noToolSettlement}
          toolRecord={result} expandWithMessage>{(settlement, loadResult) => {
            const shown = result && settlement !== result ? withFullToolRecord(visible, normalizeMessage(settlement)) : visible;
            return <>
              {shown.type !== "tool_result" && <MessageBody {...props} message={shown} onExpand={loadDetail} updates={updates} />}
              {result && !foldedSuccess(shown.tool_output_message) && <ToolResultBlock sessionId={props.sessionId} call={shown} onExpand={loadResult}
                message={shown.tool_output_message ?? shown} />}
              {shown.type === "tool_result" && updates}
              <ToolReceiptControls message={shown} sessionId={props.sessionId} />
            </>;
          }}
        </MessageDetails>;
      }}</MessageDetails>}
  </SavedToolUpdates>;
}

function StreamingMessageText({ text }: { text: string }) {
  const ref = useStreamingTextNode(text);
  return <div ref={ref} className="msg-streaming-text whitespace-pre-wrap break-words" />;
}

function MessageBody({
  message,
  sessionId,
  agentName,
  agentAvatar,
  plain = false,
  onFork,
  onRestoreInput,
  restoreInputDisabled,
  onStartNewConversation,
  formPrompts,
  onExpand,
  onResultToggle,
  updates,
}: MessageBubbleProps & { onExpand?: () => void; onResultToggle?: (open: boolean) => void; updates: ReactNode }) {
  const assistantLabel = agentName || "Assistant";
  // Mirror the header's avatar treatment: show the agent's emoji, falling
  // back to the default octopus when an agent exists but set no avatar.
  const assistantAvatar = agentName ? agentAvatar || "🐙" : null;
  const asyncQuestion = !plain && message.role === "assistant" &&
    (message.tool_input?.async_questions_preview === true || hasAsyncQuestions(message.tool_input?.native_item));
  switch (message.type) {
    case "native_subagent":
      return <NativeSubagentCard sessionId={sessionId} row={message} parent={message.helper_parent} />;
    case "thinking":
      return message.tool_input?.provider === "antigravity-cli"
        ? <p className="msg msg-thinking whitespace-pre-wrap break-words border-l border-border pl-3 text-sm text-muted-foreground"
            aria-label="Antigravity reasoning">{message.content}</p>
        : null;
    case "text":
      if (message.role === "system" && message.tool_input?.acp_session_message) {
        return <div className="msg msg-system space-y-1 py-1 text-sm text-muted-foreground">
          <div className="font-medium">Session message</div>
          <div className="whitespace-pre-wrap break-words">{message.content}</div>
        </div>;
      }
      if (message.role === "user") {
        const source = requestSource(message);
        if (source === "handoff" && typeof message.content === "string") {
          const id = message.tool_input?.handoff_id;
          return <details className="msg msg-system py-1 text-sm text-muted-foreground">
            <summary>Ticket handoff{typeof id === "string" ? ` · ${id}` : ""}</summary>
            <div className="mt-2 whitespace-pre-wrap break-words">{message.content}</div>
          </details>;
        }
        const bgResult = backgroundResultMessage(message);
        const rawContext = message.tool_input?.request_context;
        const context = rawContext && typeof rawContext === "object" ? rawContext as Record<string, unknown> : {};
        const { copied_return: copied, return_client_id: clientId, request_id: requestId } = context;
        const steerGroup = message.tool_input?.native_steer_group;
        const group = steerGroup && typeof steerGroup === "object" && "request_id" in steerGroup
          && "input_group_id" in steerGroup && typeof steerGroup.request_id === "string"
          && typeof steerGroup.input_group_id === "string" ? steerGroup : null;
        const nativeSteer = message.tool_input?.native_steer === true;
        const addedLabel = group ? "sent to this turn · processing unconfirmed" : "native input · processing unconfirmed";
        const returnStatus = copied && typeof copied === "object"
          ? <CopiedManagedReturnStatus evidence={copied} />
          : typeof clientId === "string" && typeof requestId === "string"
            ? <ManagedReturnStatus key={requestId} sessionId={sessionId} clientId={clientId} requestId={requestId} />
            : undefined;
        if (bgResult) return <BgTaskResultMessage {...bgResult} status={returnStatus} />;
        if (source === "wiki" && typeof message.content === "string" &&
            message.content.startsWith("[wiki-maintenance-result]")) {
          return <div className="msg msg-system py-1 text-center text-xs text-muted-foreground">
            Wiki maintenance results received
          </div>;
        }
        // Agent-to-agent delegation injection (reply / question /
        // error). The DelegationManager injects these as user-message
        // turns starting with a `[agent-…:<name> delegation=…]` prefix.
        const delegationEvent = (source === undefined || source === "delegation") && parseDelegationEvent(
          typeof message.content === "string" ? message.content : undefined
        );
        if (delegationEvent) {
          return <AgentDelegationEventCard event={delegationEvent} status={returnStatus} />;
        }
        return (
          /* No "You" label: the design says who spoke with the bubble's side
             and fill, and a label on every turn doubles the vertical noise in
             a long transcript. Rewind stays, revealed on hover. */
          <div className="msg msg-user group flex justify-end">
            <div className="max-w-[64%] space-y-1">
              {source && source !== "human" && <div className="msg-source-badge text-right text-xs text-muted-foreground">
                Auto · {source}
              </div>}
              {onFork && typeof message.seq === "number" && (source === undefined || source === "human") && (
                /* `pr-12` reserves the corner the hover timestamp occupies —
                   the two used to overlap, with the time drawn over the label. */
                <div className="flex justify-end pr-12">
                  <button
                    type="button"
                    data-testid="fork-from-here"
                    className="fork-from-here inline-flex items-center gap-1 text-[11px] text-gray-700 opacity-0 transition-opacity hover:text-primary group-hover:opacity-100"
                    title="Rewind to this message and redo it"
                    onClick={() => onFork(message.seq as number)}
                  >
                    <IconGitFork size={12} />
                    Rewind to here
                  </button>
                </div>
              )}
              <div className="msg-content inline-block whitespace-pre-wrap break-words rounded-[14px] rounded-br-[4px] bg-primary px-4 py-3 text-[14px] leading-relaxed text-white">
                {message.content}
              </div>
              {(message.steered || nativeSteer) && (
                /* Sent INTO the turn that was already running, rather than
                 * queued behind it (inline-steering.md §12). Worth saying so:
                 * the two look identical in the transcript but behave very
                 * differently, and knowing which you got is the whole point of
                 * having pressed enter mid-turn. */
                <div className="msg-steered-marker flex justify-end" data-opening-request-id={group?.request_id}
                  data-input-group-id={group?.input_group_id}>
                  <span className="inline-flex items-center gap-1 font-mono text-[10.5px] text-primary-300">
                    <IconArrowBarToRight size={11} />
                    {nativeSteer ? addedLabel : "sent to the running turn"}
                  </span>
                </div>
              )}
              {message.attachments && message.attachments.length > 0 && (
                <AttachmentList
                  attachments={message.attachments}
                  sessionId={sessionId}
                />
              )}
            </div>
          </div>
        );
      }
      return (
        /* Ordinary replies use plain prose; async questions need a visible
           reply cue while keeping the original text and options together. */
        <div className="msg msg-assistant flex gap-3">
          <span
            className="tile tile-lg tile-plain mt-0.5"
            title={assistantLabel}
            aria-label={assistantLabel}
          >
            {assistantAvatar || "🐙"}
          </span>
          {/* `pr-12`: the hover timestamp sits in the row's top-right corner, so
              the first line of prose stops before it instead of running under it. */}
          <div
            role={asyncQuestion ? "region" : undefined}
            aria-label={asyncQuestion ? "Question for you" : undefined}
            className={`msg-content markdown min-w-0 flex-1 pr-12 text-[14px] leading-[1.65] text-gray-900 ${
              asyncQuestion ? "msg-async-question rounded-lg border-2 border-primary/50 bg-primary-50 p-4" : ""
            }`}
          >
            {asyncQuestion && <>
              <div className="flex items-center gap-2 font-semibold text-primary">
                <IconHelpCircle size={20} aria-hidden />
                Question for you
              </div>
              <p className="text-sm text-muted-foreground">
                Reply in the message box. The agent may continue working while you reply.
              </p>
            </>}
            {plain ? (
              <StreamingMessageText text={message.content || ""} />
            ) : (
              <CompletedMarkdown source={message.content || ""} sessionId={sessionId} />
            )}
          </div>
        </div>
      );

    case "tool_use":
      return <ToolUseBlock message={message} onExpand={onExpand}
        updates={updates} />;

    case "tool_result":
      return <><ToolResultBlock message={message} sessionId={sessionId} onExpand={onExpand} onExpandedChange={onResultToggle} />{updates}</>;

    case "tool_approval_request":
      return (
        <div className="msg msg-approval rounded-lg border border-yellow-200 bg-yellow-50 overflow-hidden">
          <div className="px-3 py-2 text-sm">
            <strong>{message.tool_name || "Tool"}</strong>
            <span className="text-muted-foreground"> · Historical tool approval request</span>
          </div>
          <pre className="border-t border-yellow-200 bg-card/60 px-3 py-2 text-xs font-mono overflow-x-auto whitespace-pre-wrap break-words max-h-60 overflow-y-auto">
            {JSON.stringify(message.tool_input, null, 2)}
          </pre>
        </div>
      );

    case "question_request":
    case "question_snoozed":
      return null; // handled by QuestionPrompt

    case "question_closed": {
      const { primary, detail } = questionClosure(message);
      return (
        <div className="msg msg-question-closed px-4 py-2 text-xs text-muted-foreground">
          {primary}
          {detail && detail !== primary && <details><summary>Original closure details</summary><p>{detail}</p></details>}
        </div>
      );
    }

    case "question_answer": {
      const resolution = message.tool_input?.question_resolution as
        { disposition?: string; source?: { kind?: string } } | undefined;
      const source = resolution?.source?.kind;
      const label = resolution?.disposition === "expired" ? "System · expired" : source === "account" ? "You" :
        source === "agent" ? "Agent" : source === "system" ? "System" : "Answer · source unknown";
      return (
        <div className="msg msg-user flex justify-end">
          <div className="max-w-[85%] space-y-1">
            <div className="msg-label text-xs font-semibold text-muted-foreground text-right">
              {label}
            </div>
            <div className="msg-content msg-question-answer inline-block whitespace-pre-wrap break-words rounded-[14px] rounded-br-[4px] bg-primary px-4 py-3 text-[14px] italic leading-relaxed text-white">
              {message.content}
            </div>
          </div>
        </div>
      );
    }

    case "result":
      return <OutcomeResult message={message} onRestoreInput={onRestoreInput} restoreInputDisabled={restoreInputDisabled}
        formPrompts={formPrompts} />;

    case "recovery":
      return <RecoveryMessage message={message} onStartNewConversation={onStartNewConversation} />;

    // Client hints and durable notices for retained results share the same
    // presentation, without attributing them to the user or the assistant.
    case "notice":
    case "delivery_notice":
      return (
        <div className="msg msg-notice flex justify-center py-1">
          <span
            className={`notice-pill max-w-[85%] rounded-full border px-3 py-1 text-xs ${
              message.is_error
                ? "border-destructive/30 bg-destructive/10 text-destructive"
                : "border-border bg-muted text-muted-foreground"
            }`}
          >
            {message.content}
          </span>
        </div>
      );

    case "error":
      return (
        <div className="msg msg-error space-y-1">
          <div className="msg-label text-xs font-semibold text-destructive">
            Error
          </div>
          <div className="msg-content whitespace-pre-wrap break-words rounded-xl border border-danger-border bg-danger-bg px-4 py-3 text-[13.5px] text-destructive">
            {message.content}
          </div>
        </div>
      );

    default:
      return null;
  }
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
  const preview = (() => {
    if (!input || typeof input !== "object" || Array.isArray(input)) return null;
    const kind = acpToolKind(message);
    if (kind === "command" && "CommandLine" in input && typeof input.CommandLine === "string") return input.CommandLine;
    if (kind === "file" && "Path" in input && typeof input.Path === "string") return input.Path;
    if ("command" in input) return String(input.command).slice(0, 80);
    if ("file_path" in input) return String(input.file_path);
    return null;
  })();

  return (
    <div className="space-y-1.5">
      <div className="msg msg-tool overflow-hidden rounded-lg border border-gray-300 bg-gray-50">
        <button
          type="button"
          /* `pr-12`, like every other shape: the hover timestamp lives in
             this corner, and a long tool argument would run under it. */
          className="tool-header flex w-full items-center gap-2 px-3 py-2 pr-12 text-left font-mono text-[12px] transition-colors hover:bg-gray-100"
          aria-expanded={expanded}
          onClick={() => { if (!expanded) onExpand?.(); setExpanded(!expanded); }}
        >
          <span className="tool-icon text-muted-foreground shrink-0">
            {expanded ? <IconChevronDown size={14} /> : <IconChevronRight size={14} />}
          </span>
          <IconTool size={14} className="text-primary shrink-0" />
          <span className="tool-name min-w-0 break-words font-medium text-primary">
            {action ? `${action} · ${message.tool_name}` : message.tool_name}
          </span>
          {folded && <span className="text-green-700">Completed</span>}
          {preview && (
            <code className="tool-preview truncate text-xs text-muted-foreground font-mono">
              {preview}
            </code>
          )}
        </button>
        {expanded && <>
          <ToolInputDetails message={message} />
          {folded && <p className="px-4 py-2 text-xs">{toolResultPresentation(message.tool_output_message!).detail()}</p>}
          {message.tool_output_capture ? <pre className="tool-detail whitespace-pre-wrap break-words px-4 py-2.5 font-mono text-xs">
            {toolResultPresentation(message).detail()}
          </pre> : <>
            {message.tool_content && !(message.tool_output_message && usesSavedAcpOutput(message.tool_output_message)) &&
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

function delegationInput(value: unknown): Record<string, unknown> | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) return;
  const fields = value as Record<string, unknown>;
  if (fields.ServerName === "ask_agent" && fields.ToolName === "ask") {
    const args = fields.Arguments;
    return args && typeof args === "object" && !Array.isArray(args) ? args as Record<string, unknown> : undefined;
  }
  return fields;
}

/** Task controls follow the original settlement, even in a cold window. */
function ToolReceiptControls({ sessionId, message }: { sessionId: string; message: Message }) {
  const settlement = message.runtime_metadata?.record ? projectToolCall(message, undefined) : undefined;
  if (settlement?.result?.tool_receipt_deferred) {
    return <p className="px-3 py-2 text-xs text-muted-foreground">The task receipt is available in the full saved result.</p>;
  }
  const receipt = settlement?.receipt;
  if (receipt?.kind === "bg" && receipt.task_id) return <BgTaskChip sessionId={sessionId} taskId={receipt.task_id} />;
  if (!receipt && message.type === "tool_use" && message.tool_name === "mcp__bg__run") {
    return <BgChipForToolUse sessionId={sessionId} message={message} />;
  }
  if (receipt?.kind !== "delegation" && (message.type !== "tool_use" || message.tool_name !== "mcp__ask_agent__ask")) return null;
  const input = message.type === "tool_use" ? delegationInput(effectiveToolInput(message)) : undefined;
  const request = typeof input?.request === "string" ? input.request : "";
  if (!receipt && !request) return null;
  return <AgentDelegationRequestCard sessionId={sessionId} message={message}
    agentName={typeof input?.name === "string" ? input.name : ""}
    continued={typeof input?.delegation_id === "string"} request={request}
    files={Array.isArray(input?.files) ? input.files.filter((file): file is string => typeof file === "string") : undefined} />;
}

function BgChipForToolUse({ sessionId, message }: { sessionId: string; message: Message }) {
  const messages = useSessionStore((s) => s.messages[sessionId]);
  const projection = useMemo(() => projectToolCall(message, messages), [message, messages]);
  const taskId = projection.receipt?.kind === "bg" ? projection.receipt.task_id : undefined;
  if (taskId) return <BgTaskChip sessionId={sessionId} taskId={taskId} />;
  return <div className="octo-bgtask-chip inline-flex items-center gap-2 rounded-md border border-border bg-muted/40 px-2.5 py-1.5 text-xs text-muted-foreground">
    <span>{projection.failed ? "Background command failed to start" : projection.result ? "Background task receipt unavailable" : "Waiting for background task receipt…"}</span>
  </div>;
}

function BgTaskResultMessage({ body, summary, status }: { body: string; summary: string; status?: ReactNode }) {
  const [expanded, setExpanded] = useState(false);
  return (
    <div className="msg msg-bg-result flex justify-end">
      <div className="max-w-[85%] space-y-1">
        <div className="msg-label text-xs font-semibold text-muted-foreground text-right flex items-center justify-end gap-1.5">
          <IconRobot size={12} className="text-muted-foreground" />
          <span>Auto · bg-task result</span>
        </div>
        {status}
        <button
          type="button"
          onClick={() => setExpanded((e) => !e)}
          className="msg-content w-full text-left inline-block rounded-lg border border-dashed border-border bg-muted/30 px-4 py-3 text-sm text-foreground hover:bg-muted/50 transition-colors"
          title={expanded ? "Collapse" : "Expand full result"}
          aria-expanded={expanded}
        >
          <div className="flex items-start gap-2">
            <span className="text-muted-foreground shrink-0 mt-0.5">
              {expanded ? <IconChevronDown size={12} /> : <IconChevronRight size={12} />}
            </span>
            {expanded ? (
              <pre className="m-0 flex-1 font-mono text-xs whitespace-pre-wrap break-words">
                {body}
              </pre>
            ) : (
              <span className="flex-1">{summary}</span>
            )}
          </div>
        </button>
      </div>
    </div>
  );
}
