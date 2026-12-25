import { useEffect, useRef, useState } from "react";
import { useShallow } from "zustand/react/shallow";
import { useSessionStore } from "../stores/sessionStore";
import { confirmQuestionReceipt, discardQuestionDraft, observeQuestionResolution, questionDraftText, type RetainContinuationInput } from "../lib/questionDrafts";
import { Button } from "./ui/button";
import type { PendingAttachment } from "../hooks/useDraftAttachments";

interface Props {
  sessionId: string;
  composerOccupied: boolean;
  onContinue: (key: string, content: string, attachments: PendingAttachment[]) => void;
  onAcceptedInput: RetainContinuationInput;
}

export function QuestionDraftRecovery({ sessionId, composerOccupied, onContinue, onAcceptedInput }: Props) {
  const [checking, setChecking] = useState<Record<string, boolean>>({});
  const [errors, setErrors] = useState<Record<string, string>>({});
  const activeRef = useRef(true);
  useEffect(() => {
    activeRef.current = true;
    return () => {
      activeRef.current = false;
    };
  }, [sessionId]);
  const drafts = useSessionStore(useShallow((state) => Object.fromEntries(
    Object.entries(state.questionDrafts).filter(([, draft]) => draft.sessionId === sessionId))));
  const closed = useSessionStore((state) => state.closedQuestionIds[sessionId]);
  const messages = useSessionStore((state) => state.messages[sessionId]);
  const pending = useSessionStore((state) => state.pendingQuestions[sessionId]);
  useEffect(() => {
    for (const [key, draft] of Object.entries(drafts)) {
      if (draft.sessionId !== sessionId || draft.transmission?.kind !== "answer") continue;
      for (const message of messages ?? []) {
        if (message.tool_use_id === draft.question.question_id && message.tool_input?.question_resolution) {
          observeQuestionResolution(key, message.tool_input.question_resolution);
        }
      }
    }
  }, [drafts, sessionId, messages]);
  const confirm = async (key: string) => {
    setChecking((prev) => ({ ...prev, [key]: true }));
    setErrors((prev) => {
      if (!(key in prev)) return prev;
      const next = { ...prev };
      delete next[key];
      return next;
    });
    try {
      await confirmQuestionReceipt(key, onAcceptedInput);
    } catch (failure) {
      if (!activeRef.current) return;
      const message = failure instanceof Error ? failure.message : "Original receipt is still unknown.";
      setErrors((prev) => ({ ...prev, [key]: message }));
    } finally {
      if (activeRef.current) {
        setChecking((prev) => {
          if (!(key in prev)) return prev;
          const next = { ...prev };
          delete next[key];
          return next;
        });
      }
    }
  };
  return Object.entries(drafts).filter(([, draft]) => draft.sessionId === sessionId &&
    (closed?.[draft.question.question_id] || draft.transmission?.state === "unknown" ||
      !pending?.some((question) => question.question_id === draft.question.question_id))).map(([key, draft]) => (
    <div key={key} role="status" className="mb-2 rounded-md border border-border p-3 text-sm">
      <p>{closed?.[draft.question.question_id] ? "This question closed." : "The original question status is unconfirmed."} Your saved input is kept here.</p>
      {draft.transmission?.state === "unknown" && <p>Original acceptance is unknown. Check its receipt before continuing; no input will be resent.</p>}
      {draft.transmission?.message && <p>{draft.transmission.message}</p>}
      {errors[key] && <p role="alert">{errors[key]}</p>}
      <details><summary>Saved answer draft</summary><pre className="whitespace-pre-wrap">{draft.transmission?.content ?? questionDraftText(draft)}</pre>
        {draft.transmission?.attachments?.map((attachment) => <p key={attachment.uid}>{attachment.file.name}</p>)}
      </details>
      <Button size="sm" variant="outline" disabled={composerOccupied || !closed?.[draft.question.question_id] ||
        draft.transmission?.state === "unknown" || draft.transmission?.state === "pending" || draft.transmission?.state === "readonly"}
        onClick={() => onContinue(key, draft.transmission?.content ?? questionDraftText(draft), draft.transmission?.attachments ?? [])}>Continue as new message</Button>
      <Button size="sm" variant="outline" disabled={Boolean(checking[key])}
        onClick={() => void confirm(key)}>{checking[key] ? "Checking…" : "Check original receipt"}</Button>
      <Button size="sm" variant="ghost" onClick={() => discardQuestionDraft(key)}>Discard answer draft</Button>
      {composerOccupied && <p>Keep or clear your current message before previewing this answer.</p>}
    </div>
  ));
}
