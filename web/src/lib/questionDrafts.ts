import { questionDraftKey, useSessionStore, type PendingQuestion } from "../stores/sessionStore";
import { accountFetch } from "./accountFetch";
import { classifySubmission, newSubmissionId, readSubmission, type SubmissionReply } from "./submission";
import type { PendingAttachment } from "../hooks/useDraftAttachments";
import { formContent, type AcpFormAnswer, type AcpFormDraft } from "./acpForms";

export interface AnswerPayload {
  selected?: string[];
  text?: string;
}

export type QuestionAnswerPayload = AnswerPayload[] | AcpFormAnswer;

export interface QuestionDraft {
  sessionId: string;
  accountGeneration: number;
  question: PendingQuestion;
  answers: AnswerPayload[];
  formValues?: AcpFormDraft;
  transmission?: {
    kind: "answer" | "continuation";
    id: string;
    answers: AnswerPayload[];
    formValues?: AcpFormDraft;
    state: "pending" | "unknown" | "rejected" | "readonly";
    content?: string;
    attachments?: PendingAttachment[];
    message?: string;
    receipt?: SubmissionReply;
    recoveryOfClientId?: string;
  };
}

export type RetainContinuationInput = (requestId: string, input: {
  sessionId: string; text: string; attachments: PendingAttachment[];
}) => void;

export function beginQuestionSnooze(sessionId: string, key: string): string | undefined {
  let commandId: string | undefined;
  useSessionStore.setState((state) => {
    const snoozes = state.questionSnoozes[sessionId];
    const previous = snoozes?.[key];
    if (previous && previous.state !== "not_sent") return state;
    if (!state.pendingQuestions[sessionId]?.some((question) =>
      !question.snoozed && questionDraftKey(state.accountGeneration, sessionId, question) === key)) return state;
    commandId = newSubmissionId();
    return { questionSnoozes: { ...state.questionSnoozes, [sessionId]: { ...snoozes, [key]: { state: "requested", commandId } } } };
  });
  return commandId;
}

export function recordQuestionSnoozeFailure(sessionId: string, key: string, commandId: string, error: string, notSent: boolean): void {
  useSessionStore.setState((state) => {
    const snoozes = state.questionSnoozes[sessionId];
    const snooze = snoozes?.[key];
    if (!snooze || snooze.state === "not_sent" || snooze.commandId !== commandId) return state;
    if (snooze.state === "superseded" && !notSent) return state;
    const failure = notSent
      ? { state: "not_sent" as const, error: snooze.state === "requested" ? error : undefined }
      : { state: "requested" as const, commandId, error };
    return { questionSnoozes: { ...state.questionSnoozes, [sessionId]: { ...snoozes, [key]: failure } } };
  });
}

export function saveQuestionDraft(draft: QuestionDraft): void {
  useSessionStore.setState((state) => {
    if (state.accountGeneration !== draft.accountGeneration) return state;
    if (!state.pendingQuestions[draft.sessionId]?.some((question) =>
      questionDraftKey(state.accountGeneration, draft.sessionId, question) === questionDraftKey(draft.accountGeneration, draft.sessionId, draft.question))) return state;
    const key = questionDraftKey(draft.accountGeneration, draft.sessionId, draft.question);
    return { questionDrafts: { ...state.questionDrafts, [key]: draft } };
  });
}

export function beginQuestionTransmission(key: string, transmission: NonNullable<QuestionDraft["transmission"]>): boolean {
  let started = false;
  useSessionStore.setState((state) => {
    const draft = state.questionDrafts[key];
    if (!draft || draft.transmission && draft.transmission.state !== "rejected") return state;
    started = true;
    const questionDrafts = { ...state.questionDrafts, [key]: { ...draft, transmission } };
    const snoozes = state.questionSnoozes[draft.sessionId];
    const snooze = snoozes?.[key];
    if (transmission.kind !== "answer" || !snooze || snooze.state === "superseded") return { questionDrafts };
    // A late local send failure can restore eligibility without reviving the diagnostic.
    const clearedSnooze = snooze.state === "not_sent"
      ? { state: "not_sent" as const }
      : { state: "superseded" as const, commandId: snooze.commandId };
    return {
      questionDrafts,
      questionSnoozes: { ...state.questionSnoozes, [draft.sessionId]: { ...snoozes, [key]: clearedSnooze } },
    };
  });
  return started;
}

export function finishQuestionTransmission(key: string, id: string, reply?: SubmissionReply | void, retainInput?: RetainContinuationInput): void {
  useSessionStore.setState((state) => {
    const draft = state.questionDrafts[key];
    if (!draft || draft.transmission?.id !== id) return state;
    const drafts = { ...state.questionDrafts };
    const outcome = draft.transmission.kind === "continuation" ? classifySubmission(reply, "continuation")
      : reply?.accepted && reply.state !== "unknown" ? "settled" : !reply || reply.state === "unknown" ? "unknown" : "rejected";
    if (outcome === "settled") {
      // Hand Files to the message recovery consumer before the question's
      // transmission snapshot retires, for direct and confirmed receipts.
      if (draft.transmission.kind === "continuation" && reply?.requestId && draft.transmission.attachments?.length) {
        retainInput?.(reply.requestId, { sessionId: draft.sessionId,
          text: draft.transmission.content ?? questionDraftText(draft), attachments: draft.transmission.attachments });
      }
      // A receipt confirms only the exact submitted snapshot, not later edits.
      if (draft.answers === draft.transmission.answers && draft.formValues === draft.transmission.formValues) delete drafts[key];
      else drafts[key] = { ...draft, transmission: undefined };
    } else drafts[key] = { ...draft, transmission: { ...draft.transmission,
      state: outcome === "unknown" ? "unknown" : outcome === "readonly" ? "readonly" : "rejected",
      message: reply?.message || (outcome === "readonly" ? "This continuation was withdrawn and cannot be restored." : undefined),
      receipt: reply || undefined, recoveryOfClientId: outcome === "recoverable" ? id : undefined } };
    return { questionDrafts: drafts };
  });
}

export function observeQuestionResolution(key: string, raw: unknown): boolean {
  const state = useSessionStore.getState(), draft = state.questionDrafts[key];
  if (!draft || !raw || typeof raw !== "object") return false;
  const resolution = raw as Record<string, unknown>, question = draft.question;
  if (resolution.question_id !== question.question_id || resolution.request_id !== (question.request_id ?? null)
    || resolution.attempt_id !== (question.attempt_id ?? null)
    || !["answered", "expired", "closed"].includes(String(resolution.disposition))) return false;
  const transmission = draft.transmission;
  if (transmission?.kind === "answer" && transmission.state !== "rejected") {
    if ((resolution.disposition === "answered" || resolution.form_answer != null)
      && resolution.client_command_id === transmission.id) {
      finishQuestionTransmission(key, transmission.id, { accepted: true });
    } else if (resolution.disposition !== "answered" || typeof resolution.client_command_id === "string") {
      finishQuestionTransmission(key, transmission.id, { accepted: false,
        message: "The original question closed without accepting this submitted answer." });
    }
    // A legacy answer without command correlation cannot prove who sent it.
  }
  useSessionStore.getState().removePendingQuestion(draft.sessionId, question.question_id);
  return true;
}

export async function confirmQuestionReceipt(key: string, retainInput?: RetainContinuationInput): Promise<void> {
  const state = useSessionStore.getState(), draft = state.questionDrafts[key];
  if (!draft) return;
  if (draft.transmission?.kind === "continuation") {
    const original = draft.transmission;
    const result = await readSubmission(`/api/sessions/${encodeURIComponent(draft.sessionId)}/submissions/${encodeURIComponent(original.id)}`,
      { method: "GET", headers: { Authorization: `Bearer ${state.token}` }, signal: AbortSignal.timeout(10_000) },
      { sessionId: draft.sessionId, clientId: original.id, operation: "message" });
    finishQuestionTransmission(key, original.id, result, retainInput);
    return;
  }
  const path = `/api/sessions/${encodeURIComponent(draft.sessionId)}/questions/${encodeURIComponent(draft.question.question_id)}/result`;
  const response = await accountFetch(path, { headers: { Authorization: `Bearer ${state.token}` }, signal: AbortSignal.timeout(10_000) });
  if (!response.ok) throw new Error(`Original receipt is still unknown (${response.status}).`);
  const result = await response.json();
  if (result.state !== "resolved" || !observeQuestionResolution(key, result.resolution)) {
    throw new Error("Original answer acceptance is still unconfirmed. No input was resent.");
  }
}

export function discardQuestionDraft(key: string): void {
  useSessionStore.setState((state) => {
    const drafts = { ...state.questionDrafts };
    delete drafts[key];
    return { questionDrafts: drafts };
  });
}

export function questionDraftText(draft: QuestionDraft): string {
  if (draft.question.form && draft.formValues) {
    const body = formContent(draft.question.form, draft.formValues) ?? draft.formValues;
    return draft.question.form.message + "\n\n" + JSON.stringify(body, null, 2);
  }
  return "Continuing a closed question (new message):\n\n" + draft.question.questions.map((question, index) => {
    const answer = draft.answers[index];
    return `Q: ${question.question}\nA: ${answer?.text || answer?.selected?.join(", ") || "(unanswered)"}`;
  }).join("\n\n");
}
