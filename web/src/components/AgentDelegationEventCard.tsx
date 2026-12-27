import { selectSession } from "../lib/selectSession";
import { observeSession } from "../lib/hydrateSession";
/**
 * Renders one of the three turn-injection artifacts a delegation can
 * produce, parsed from the user-message text the backend's
 * DelegationManager injected into the parent session:
 *
 *   `[agent-reply:<name> delegation=<id>]\n<body>`
 *   `[agent-question:<name> delegation=<id> question_id=<qid>]\n<body>`
 *   `[agent-error:<name> delegation=<id> reason=<r>]\n<body>`
 *
 * Each becomes a card with the target agent's name in the header,
 * the body in an expandable region, and a deep-link into the
 * delegation's child session. The question variant deliberately
 * renders options as PLAIN TEXT — the principal-chain rule
 * (agent-collaboration.md §6) says the human is NOT supposed to
 * answer a delegated agent's question; the parent agent's model is.
 */

import { memo, useEffect, useId, useRef, useState, type ReactNode } from "react";
import Markdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  IconArrowBackUp,
  IconChevronDown,
  IconChevronRight,
  IconExclamationCircle,
  IconExternalLink,
  IconMessageQuestion,
  IconSubtask,
} from "@tabler/icons-react";

import { useSessionStore } from "../stores/sessionStore";

export type DelegationEventKind = "reply" | "question" | "error";

export interface ParsedDelegationEvent {
  kind: DelegationEventKind;
  agentName: string;
  delegationId: string;
  questionId?: string;
  reason?: string;
  body: string;
}

// Agent names can have spaces ("Code Reviewer", "E2E DelegTarget").
// Match the name non-greedily up to the literal " delegation=" or
// " question_id=" / " reason=" separator. The id is a simple
// identifier with no whitespace or `]`. The error reason may contain
// spaces, so we let it match anything up to the closing `]`.
const REPLY_RE = /^\[agent-reply:(.+?)\s+delegation=([^\]\s]+)\]\n?/;
const QUESTION_RE =
  /^\[agent-question:(.+?)\s+delegation=(\S+)\s+question_id=([^\]\s]+)\]\n?/;
const ERROR_RE =
  /^\[agent-error:(.+?)\s+delegation=(\S+)\s+reason=([^\]]+)\]\n?/;

/**
 * Try to parse a user-message content string as a delegation event.
 * Returns null when the string doesn't start with any of the three
 * known prefixes — callers fall back to the plain user-message
 * rendering. Exported separately so MessageBubble can detect first,
 * then decide to render this card.
 */
export function parseDelegationEvent(
  content: string | undefined
): ParsedDelegationEvent | null {
  if (!content) return null;
  let m = content.match(REPLY_RE);
  if (m) {
    return {
      kind: "reply",
      agentName: m[1],
      delegationId: m[2],
      body: content.slice(m[0].length),
    };
  }
  m = content.match(QUESTION_RE);
  if (m) {
    return {
      kind: "question",
      agentName: m[1],
      delegationId: m[2],
      questionId: m[3],
      body: content.slice(m[0].length),
    };
  }
  m = content.match(ERROR_RE);
  if (m) {
    return {
      kind: "error",
      agentName: m[1],
      delegationId: m[2],
      reason: m[3].trim(),
      body: content.slice(m[0].length),
    };
  }
  return null;
}

function KindIcon({ kind }: { kind: DelegationEventKind }) {
  if (kind === "question") {
    return <IconMessageQuestion size={14} className="text-yellow-700" />;
  }
  if (kind === "error") {
    return <IconExclamationCircle size={14} className="text-destructive" />;
  }
  return <IconSubtask size={14} className="text-primary" />;
}

const KIND_LABEL: Record<DelegationEventKind, string> = {
  reply: "replied",
  question: "is asking",
  error: "ended with an error",
};

const KIND_BORDER: Record<DelegationEventKind, string> = {
  reply: "border-primary/40 bg-primary/5",
  question: "border-yellow-600/40 bg-yellow-50",
  error: "border-destructive/40 bg-destructive/5",
};

// Replies are forwarded text. Keep destinations readable without adding
// nested actions to the toggle or requesting media from a child's message.
const replyComponents: Components = {
  a: ({ children, href }) => <>{children}{href && href !== children && ` (${href})`}</>,
  img: ({ alt, src }) => <>{alt || "Image"}{src && ` (${src})`}</>,
};

const ReplyText = memo(function ReplyText({ text, preview = false }: { text: string; preview?: boolean }) {
  return <Markdown remarkPlugins={[remarkGfm]} components={replyComponents}
    allowedElements={preview ? ["strong", "em", "del", "code", "img"] : undefined} unwrapDisallowed>
    {text}
  </Markdown>;
});

export function AgentDelegationEventCard({
  event,
  status,
}: {
  event: ParsedDelegationEvent;
  status?: ReactNode;
}) {
  const [expanded, setExpanded] = useState(event.kind !== "reply");
  const previewId = useId();
  const childSession = useSessionStore((s) =>
    s.sessions.find((sess) => sess.id === event.delegationId) ??
    s.archivedSessions.find((sess) => sess.id === event.delegationId)
  );
  const token = useSessionStore((s) => s.token);
  const accountGeneration = useSessionStore((s) => s.accountGeneration);
  const connected = useSessionStore((s) => s.connected);
  const dispatchGeneration = useSessionStore((s) => s.dispatchGeneration);
  const connectedScope = useRef<{ account: number; child: string } | null>(null);

  // The creation event covers live children. A historical child may be
  // absent from the initial live list, so resolve its link by id.
  useEffect(() => {
    const child = event.delegationId;
    if (!token || !child) return;
    // An initial lookup can run over HTTP alone. Once the socket drops,
    // retire the pending read and wait for reconnect within that scope.
    if (connected) connectedScope.current = { account: accountGeneration, child };
    else if (connectedScope.current?.account === accountGeneration && connectedScope.current.child === child) return;
    if (childSession) return;
    const read = observeSession(child, "metadata");
    void read.done.catch(() => {});
    return read.cancel;
  }, [
    event.delegationId,
    childSession,
    token,
    accountGeneration,
    connected,
    dispatchGeneration,
  ]);

  const openChild = () => {
    if (!childSession) return;
    void selectSession(childSession.id, childSession.agent_id);
  };

  const headerText = (
    <>
      <span className="font-medium">{event.agentName}</span>
      <span className="text-muted-foreground"> {KIND_LABEL[event.kind]}</span>
      {event.kind === "error" && event.reason && (
        <>
          <span className="text-muted-foreground"> — </span>
          <span className="text-destructive">{event.reason}</span>
        </>
      )}
    </>
  );

  // Bound the work done for a folded reply even when it has no line break.
  const firstLine = event.body.slice(0, 512).trimStart().split("\n", 1)[0];

  return (
    <div className="msg msg-agent-delegation-event flex justify-end">
      <div className="min-w-0 max-w-full space-y-1 [overflow-wrap:anywhere] sm:max-w-[85%]">
        <div
          className="msg-label flex items-center justify-end gap-1.5 pr-28 text-right text-xs font-semibold text-muted-foreground"
          data-delegation-kind={event.kind}
        >
          <IconArrowBackUp size={12} className="shrink-0 text-muted-foreground" />
          <span>From delegation · {event.delegationId.slice(0, 8)}</span>
        </div>
        {status}
        <div
          className={`agent-delegation-card rounded-lg border px-3 py-2.5 text-sm ${KIND_BORDER[event.kind]}`}
        >
          <button
            type="button"
            onClick={() => setExpanded((e) => !e)}
            className="flex w-full items-start gap-2 text-left [&>svg]:shrink-0"
            aria-label={`${event.agentName} ${KIND_LABEL[event.kind]}${event.reason ? " — " + event.reason : ""}`}
            aria-describedby={expanded ? undefined : previewId}
            aria-expanded={expanded}
          >
            <span className="text-muted-foreground shrink-0 mt-0.5">
              {expanded ? (
                <IconChevronDown size={14} />
              ) : (
                <IconChevronRight size={14} />
              )}
            </span>
            <KindIcon kind={event.kind} />
            <span className="min-w-0 flex-1 leading-snug">
              {headerText}
              {!expanded && (
                <span id={previewId} className="block text-xs text-muted-foreground truncate mt-0.5">
                  {event.kind === "reply" ? <ReplyText text={firstLine} preview /> : firstLine}
                </span>
              )}
            </span>
          </button>
          {expanded && (event.kind === "reply" ? (
            <div className="agent-delegation-body markdown mt-2 text-[13px] leading-relaxed text-foreground sm:ml-6">
              <ReplyText text={event.body} />
            </div>
          ) : (
            <pre className="agent-delegation-body mt-2 ml-6 whitespace-pre-wrap text-xs text-foreground font-sans leading-relaxed">
              {event.body}
            </pre>
          ))}
          {event.kind === "question" && expanded && (
            <div className="mt-2 ml-6 text-[11px] italic text-muted-foreground">
              The other agent is waiting. Decide whether to answer
              directly via <code>mcp__ask_agent__answer</code>,
              escalate to the user with your own{" "}
              <code>mcp__ask__user</code>, or cancel via{" "}
              <code>mcp__ask_agent__cancel</code>.
            </div>
          )}
          <div className="mt-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] sm:ml-6">
            {childSession && (
              <button
                type="button"
                onClick={openChild}
                className="btn-open-delegation inline-flex min-w-0 items-center gap-1 text-left text-primary hover:underline"
              >
                <IconExternalLink size={11} className="shrink-0" />
                Open {event.agentName}&apos;s session
              </button>
            )}
            <span className="text-muted-foreground/70">
              delegation_id={event.delegationId}
              {event.questionId ? ` · question_id=${event.questionId}` : ""}
            </span>
          </div>
        </div>
      </div>
    </div>
  );
}
