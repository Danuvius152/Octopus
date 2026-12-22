import { useCallback, useSyncExternalStore } from "react";
import type { WikiJobCard, WikiJobDetail, WikiJobOutput } from "../api";
import { onSessionForgotten, useSessionStore, wikiJobConfirmationKey } from "../stores/sessionStore";
import { newSubmissionId } from "./submission";
import { RequestDeadline } from "./requestDeadline";
import { errorMessage } from "./utils";

const API = window.location.origin;
// Match the existing application/schedule list contract. The deadline covers
// headers AND the decoded body, even if a transport ignores abort.
const READ_TIMEOUT_MS = 30_000;
type AccountScope = Pick<ReturnType<typeof useSessionStore.getState>, "token" | "accountGeneration" | "dispatchGeneration">;
type ReadScope = AccountScope & { observation: number };
let observation = 0;
// Controls survive a reconnect, but cannot re-enter a page after it was left.
let controlObservation = 0;
// Dialogs and pages are observers. Only an account or service change retires
// every unconfirmed operation in this tab.
let submissionOrder = 0;
type PendingControl = { id: string; generation: string; accepted: boolean; order: number; version: number };
const pendingControls = new Map<string, PendingControl>();
function readScope(): ReadScope {
  const { token, accountGeneration, dispatchGeneration } = useSessionStore.getState();
  return { token, accountGeneration, dispatchGeneration, observation };
}
function wikiGeneration(state: ReturnType<typeof useSessionStore.getState>, sessionId: string | null) {
  // Archived sessions expose the service generation via context, without a dispatch snapshot.
  return state.dispatchGeneration ?? (sessionId && state.contextStates[sessionId]?.generation) ?? null;
}
export function useWikiGeneration(sessionId: string) {
  return useSessionStore((state) => wikiGeneration(state, sessionId));
}
export function pendingWikiVersion(sessionId: string, card: JobIdentity, state = useSessionStore.getState()) {
  return state.wikiJobDirty[sessionId]?.[`${card.vault_id}/${card.job_id}`]?.state_version ?? 0;
}
function awaitingConfirmation(state: ReturnType<typeof useSessionStore.getState>, sessionId: string, card: WikiJobCard) {
  // A WS notification supersedes old actions even while list recovery stalls.
  if (pendingWikiVersion(sessionId, card, state) > card.state_version) return true;
  const generation = wikiGeneration(state, sessionId);
  if (!generation) return false;
  const confirmation = state.wikiJobConfirmations[wikiJobConfirmationKey(generation, card)];
  return !!confirmation && card.attempt <= confirmation.accepted.attempt && !confirmation.confirmedBy.has(sessionId);
}
export function wikiJobsAwaitingConfirmation(state: ReturnType<typeof useSessionStore.getState>, sessionId: string) {
  return state.wikiJobs[sessionId]?.some((card) => awaitingConfirmation(state, sessionId, card)) ?? false;
}
// Restart mounted reads on exactly the same boundaries that retire their requests.
export function useWikiReadObservation() {
  return useSyncExternalStore(useSessionStore.subscribe, () => observation);
}
function sameAccountAndService(scope: AccountScope): boolean {
  const now = useSessionStore.getState();
  return now.token === scope.token && now.accountGeneration === scope.accountGeneration && now.dispatchGeneration === scope.dispatchGeneration;
}
function scopeIsCurrent(scope: ReadScope): boolean { return scope.observation === observation && sameAccountAndService(scope); }
export function wikiReadGuard(): () => boolean { const scope = readScope(); return () => scopeIsCurrent(scope); }
function wikiControlGuard(): () => boolean {
  const original = controlObservation;
  return () => controlObservation === original;
}
class RetiredWikiRead extends Error {
  constructor() { super("Account or service changed, or the task observation ended. Reopen the task details."); }
}
interface Reading {
  scope: ReadScope; controller: AbortController; again: boolean; promise: Promise<number>;
  confirmationExpired?: boolean;
}
const loading = new Map<string, Reading>();
const reads = new Set<AbortController>();
const sessionDeletions = new Map<string, number>();
const sessionControllers = new Map<string, Set<AbortController>>();

function sessionCurrent(sessionId: string, deletedAtStart: number): boolean {
  return (sessionDeletions.get(sessionId) ?? 0) === deletedAtStart;
}

onSessionForgotten((deletedId) => {
  sessionDeletions.set(deletedId, (sessionDeletions.get(deletedId) ?? 0) + 1);
  const pending = loading.get(deletedId);
  if (pending) {
    loading.delete(deletedId);
    pending.controller.abort();
  }
  const controllers = sessionControllers.get(deletedId);
  if (controllers) {
    sessionControllers.delete(deletedId);
    for (const controller of controllers) controller.abort();
  }
});

export function retireWikiJobs(sessionId: string, observation: Promise<number>): void {
  const pending = loading.get(sessionId);
  if (pending?.promise !== observation) return;
  loading.delete(sessionId);
  pending.controller.abort();
}

useSessionStore.subscribe((state, before) => {
  const accountChanged = state.token !== before.token || state.accountGeneration !== before.accountGeneration;
  const dispatchChanged = state.dispatchGeneration !== before.dispatchGeneration;
  const pageChanged = state.activeSessionId !== before.activeSessionId || state.mainView !== before.mainView;
  const generation = wikiGeneration(state, state.activeSessionId);
  const serviceChanged = generation !== wikiGeneration(before, state.activeSessionId);
  if (accountChanged) {
    pendingControls.clear();
    sessionDeletions.clear();
    for (const controllers of sessionControllers.values()) {
      for (const controller of controllers) controller.abort();
    }
    sessionControllers.clear();
  } else if (dispatchChanged || serviceChanged) {
    // Establishing dispatch retires reads, but preserves matching control identities.
    for (const [key, operation] of pendingControls) {
      if (operation.generation !== generation) pendingControls.delete(key);
    }
  }
  const controlChanged = accountChanged || pageChanged || serviceChanged || dispatchChanged;
  if (!controlChanged && state.connected === before.connected) return;
  if (controlChanged) controlObservation++;
  observation++;
  for (const pending of loading.values()) pending.controller.abort();
  loading.clear();
  for (const controller of reads) controller.abort();
});

function readJson(url: string, scope: ReadScope, signal?: AbortSignal, sessionId?: string): Promise<{ response: Response; data: unknown }> {
  return new Promise((resolve, reject) => {
    const controller = new AbortController();
    let finished = false;
    const finish = (failure?: unknown, value?: { response: Response; data: unknown }) => {
      if (finished) return;
      finished = true;
      clearTimeout(timer); reads.delete(controller);
      if (sessionId) {
        const tracked = sessionControllers.get(sessionId);
        tracked?.delete(controller);
        if (tracked && !tracked.size) sessionControllers.delete(sessionId);
      }
      signal?.removeEventListener("abort", abort);
      if (failure) reject(failure); else resolve(value!);
    };
    const abort = () => { finish(new RetiredWikiRead()); controller.abort(); };
    const timer = setTimeout(() => {
      finish(new Error("Wiki state read timed out after 30 seconds.")); controller.abort();
    }, READ_TIMEOUT_MS);
    controller.signal.addEventListener("abort", abort, { once: true });
    signal?.addEventListener("abort", abort, { once: true });
    reads.add(controller);
    if (sessionId) {
      let tracked = sessionControllers.get(sessionId);
      if (!tracked) { tracked = new Set(); sessionControllers.set(sessionId, tracked); }
      tracked.add(controller);
    }
    if (signal?.aborted || !scopeIsCurrent(scope)) { abort(); return; }
    void (async () => {
      const response = await fetch(url, { headers: { Authorization: `Bearer ${scope.token}` }, signal: controller.signal });
      const data: unknown = await response.json().catch((failure) => { if (response.ok) throw failure; return null; });
      if (controller.signal.aborted || !scopeIsCurrent(scope)) throw new RetiredWikiRead();
      return { response, data };
    })().then((value) => finish(undefined, value), (failure) => finish(failure));
  });
}

function readError(sessionId: string, error: string | null): void {
  useSessionStore.setState((state) => {
    const errors = { ...state.wikiJobReadErrors };
    if (error) errors[sessionId] = error; else delete errors[sessionId];
    return { wikiJobReadErrors: errors };
  });
}

export function isWikiJobComplete(card: WikiJobCard): boolean {
  return card.current_state !== "unavailable" && card.status === "completed" && ["none", "confirmed"].includes(card.settlement_phase)
    && (card.recording_pending ?? 0) === 0 && (card.current_index_pending ?? card.effects?.index_pending ?? 0) === 0;
}

function cardsFrom(value: unknown): WikiJobCard[] {
  if (!Array.isArray(value) || value.some((card) => !card ||
    typeof card.job_id !== "string" || typeof card.vault_id !== "string" ||
    !Number.isInteger(card.state_version) || card.state_version < 1 ||
    !Number.isInteger(card.attempt) || card.attempt < 0 ||
    typeof card.status !== "string" || typeof card.scope !== "string" ||
    typeof card.received_at !== "string" || !card.progress ||
    (card.current_state !== undefined && !["available", "unavailable"].includes(card.current_state)) ||
    (card.current_index_pending != null && (!Number.isInteger(card.current_index_pending) || card.current_index_pending < 0)) ||
    ["total", "completed", "attention", "failed"].some((key) =>
      !Number.isInteger(card.progress[key]) || card.progress[key] < 0) ||
    !Array.isArray(card.outcome_refs) || card.outcome_refs.some((ref: Record<string, unknown>) =>
      !ref || typeof ref.path !== "string" || typeof ref.revision !== "string") ||
    !["none", "pending", "attention", "unconfirmed", "confirmed"].includes(card.settlement_phase))) {
    throw new Error("Wiki maintenance returned an invalid state snapshot.");
  }
  return value as WikiJobCard[];
}

type Target = Pick<WikiJobCard, "job_id" | "vault_id" | "state_version">;

async function load(sessionId: string, offset: number, scope: ReadScope, signal?: AbortSignal, target?: Target): Promise<number> {
  // Capture both coordinates before the request. A later generation getter
  // would bless a response from the service or account that just retired.
  if (!scope.token) return 0;
  const query = new URLSearchParams({ offset: String(offset), limit: "30" });
  if (target) { query.set("job_id", target.job_id); query.set("vault_id", target.vault_id); }
  const state = useSessionStore.getState();
  const atStart = { generation: wikiGeneration(state, sessionId), confirmations: state.wikiJobConfirmations };
  const deletedAtStart = sessionDeletions.get(sessionId) ?? 0;
  const { response, data } = await readJson(`${API}/api/sessions/${encodeURIComponent(sessionId)}/wiki-jobs?${query}`, scope, signal, sessionId);
  if (signal?.aborted || !scopeIsCurrent(scope) || !sessionCurrent(sessionId, deletedAtStart)) throw new RetiredWikiRead();
  if (!response.ok) throw new Error(`Could not load Wiki maintenance (HTTP ${response.status}).`);
  const cards = cardsFrom(data);
  if (target && cards.some((card) => card.job_id !== target.job_id || card.vault_id !== target.vault_id)) {
    throw new Error("Wiki maintenance returned a different task identity.");
  }
  const current = useSessionStore.getState();
  current.mergeWikiJobs(sessionId, cards, atStart);
  return cards.length;
}

export function reconcileWikiJobs(sessionId: string): Promise<number> {
  const state = useSessionStore.getState();
  // A disconnected browser may have missed the only invalidation. Recheck
  // retained work by identity even when newer cards fill the first page.
  for (const card of state.wikiJobs[sessionId] || []) {
    state.invalidateWikiJob(sessionId, card);
  }
  return refreshWikiJobs(sessionId);
}

export function refreshWikiJobs(sessionId: string, offset = 0, signal?: AbortSignal): Promise<number> {
  const scope = readScope();
  if (offset) return load(sessionId, offset, scope, signal);
  const previous = loading.get(sessionId);
  if (previous?.confirmationExpired) retireWikiJobs(sessionId, previous.promise);
  else if (previous && scopeIsCurrent(previous.scope)) {
    previous.again = true;
    return previous.promise;
  }
  const deletedAtStart = sessionDeletions.get(sessionId) ?? 0;
  const pending: Reading = { scope, controller: new AbortController(), again: false, promise: Promise.resolve(0) };
  loading.set(sessionId, pending);
  pending.promise = (async () => {
    let count = 0;
    do {
      pending.again = false;
      count = await load(sessionId, 0, scope, pending.controller.signal);
      if (!sessionCurrent(sessionId, deletedAtStart)) throw new RetiredWikiRead();
      const state = useSessionStore.getState();
      const dirty = { ...state.wikiJobDirty[sessionId] };
      for (const card of state.wikiJobs[sessionId] ?? []) {
        if (awaitingConfirmation(state, sessionId, card)) dirty[`${card.vault_id}/${card.job_id}`] ??= card;
      }
      for (const target of Object.values(dirty)) {
        if (loading.get(sessionId) !== pending || !scopeIsCurrent(scope) || !sessionCurrent(sessionId, deletedAtStart)) return count;
        await load(sessionId, 0, scope, pending.controller.signal, target);
      }
      if (loading.get(sessionId) !== pending || !scopeIsCurrent(scope) || !sessionCurrent(sessionId, deletedAtStart)) break;
    } while (pending.again);
    if (loading.get(sessionId) === pending && sessionCurrent(sessionId, deletedAtStart)) {
      // An empty or stale exact result leaves the accepted task unresolved.
      // Keep GET recovery available even when the list itself returned 200.
      if (wikiJobsAwaitingConfirmation(useSessionStore.getState(), sessionId)) {
        throw new Error("Could not confirm the current Wiki task after acceptance.");
      }
      readError(sessionId, null);
    }
    return count;
  })().catch((failure) => {
    if (failure instanceof RetiredWikiRead) return 0;
    if (loading.get(sessionId) === pending && scopeIsCurrent(scope) && sessionCurrent(sessionId, deletedAtStart)) readError(sessionId, errorMessage(failure, "Could not load Wiki maintenance."));
    throw failure;
  }).finally(() => {
    if (loading.get(sessionId) === pending) loading.delete(sessionId);
  });
  return pending.promise;
}

export type WikiControlResult = { state: "accepted"; message: string; refresh: Promise<boolean> } | { state: "obsolete" };

async function confirmWikiJob(sessionId: string, card: WikiJobCard): Promise<boolean> {
  const current = wikiReadGuard();
  const deletedAtStart = sessionDeletions.get(sessionId) ?? 0;
  let request = refreshWikiJobs(sessionId);
  const deadline = new RequestDeadline();
  try {
    while (true) {
      // The list owns read errors. Only this task's merge can confirm it.
      const count = await deadline.wait(request.catch(() => 0));
      if (!current() || !sessionCurrent(sessionId, deletedAtStart)) return false;
      if (!awaitingConfirmation(useSessionStore.getState(), sessionId, card)) return true;
      const pending = loading.get(sessionId);
      if (!pending) return false;
      if (count === null) {
        if (pending.promise === request) pending.confirmationExpired = true;
        readError(sessionId, "Wiki task confirmation timed out after 30 seconds.");
        return false;
      }
      // Another control expired and a refresh replaced the shared read.
      // Follow that read without starting a request or extending our deadline.
      if (pending.promise === request) return false;
      request = pending.promise;
    }
  } finally { deadline.finish(); }
}

type ControlAction = "cancel" | "retry" | "verify" | "readmit";
type ControlScope = { paths?: string[]; creation?: { purpose: "requested_knowledge_page"; paths: string[] } };

const actionNames = { cancel: "Cancellation", retry: "Continuation", verify: "Verification", readmit: "Scope readmission" };
type Feedback = { busy: boolean; submitting?: string; receipt?: string; error?: string; unconfirmed?: boolean };
class WikiControlRejection extends Error {}
const idle: Feedback = { busy: false };
type ControlView = {
  listeners: Set<() => void>;
  feedback: Feedback;
  operationId?: string;
};
// Presentation belongs to mounted observers on one page. Operation IDs and
// accepted versions must outlive that page, so neither is owned by this map.
const views = new Map<string, ControlView>();

function publish(view: ControlView, feedback: Feedback) {
  view.feedback = feedback;
  for (const notify of view.listeners) notify();
}

export async function controlWikiJob(sessionId: string, card: WikiJobCard, action: ControlAction,
  options: ControlScope = {}, view?: ControlView): Promise<WikiControlResult> {
  const state = useSessionStore.getState();
  if (!state.token) throw new Error("Sign in before controlling Wiki maintenance.");
  const generation = wikiGeneration(state, sessionId);
  if (!generation) throw new Error("Wait for the session to identify the Wiki service before trying again.");
  if (awaitingConfirmation(state, sessionId, card)) throw new Error("Refresh the task state before submitting another request.");
  const request = { expected_attempt: card.attempt, expected_vault_id: card.vault_id,
    paths: options.paths, creation: options.creation };
  const key = JSON.stringify([card.job_id, action, request]);
  const pending = pendingControls.get(key);
  const operation = pending?.generation === generation ? pending
    : { id: newSubmissionId(), accepted: false, generation, order: 0, version: card.state_version };
  // Any response for this ID must respect the newest explicit retry's evidence.
  operation.order = ++submissionOrder;
  operation.version = Math.max(operation.version, card.state_version);
  pendingControls.set(key, operation);
  const samePage = wikiControlGuard();
  const deletedAtStart = sessionDeletions.get(sessionId) ?? 0;
  const current = () => samePage() && sessionCurrent(sessionId, deletedAtStart) && (!view || (view.listeners.size > 0 && view.operationId === operation.id));
  const name = actionNames[action];
  if (view) {
    view.operationId = operation.id;
    publish(view, { busy: true, submitting: `Submitting ${name.toLowerCase()}…` });
  }
  state.invalidateWikiJob(sessionId, card);

  function accepted(): WikiControlResult {
    // A previous page can settle the ID, but only this page's own retry
    // may pick that result up here. A view confirms a given ID just once.
    if (!current() || view?.feedback.receipt) return { state: "obsolete" };
    const message = `${name} request accepted for attempt ${card.attempt}.`;
    const refresh = confirmWikiJob(sessionId, card);
    if (view) {
      publish(view, { busy: true, receipt: message });
      void refresh.then(() => { if (current()) publish(view, { busy: false, receipt: message }); });
    }
    return { state: "accepted", message, refresh };
  }

  // Stop waiting at the deadline, but still observe a delayed HTTP 200. Only
  // the first 200 for this ID can invalidate confirmations.
  const deadline = new RequestDeadline();
  try {
    const post = fetch(`${API}/api/wiki/jobs/${encodeURIComponent(card.job_id)}/${action}`, {
      method: "POST",
      headers: { Authorization: `Bearer ${state.token}`, "Content-Type": "application/json" },
      body: JSON.stringify({ ...request, operation_id: operation.id }),
    }).then((response): WikiControlResult => {
      if (response.status !== 200) throw new WikiControlRejection(response.status === 409
        ? "The task changed or its original execution is not settled. Review current state before trying again."
        : `Wiki maintenance could not ${action} (HTTP ${response.status}).`);
      if (operation.accepted) return accepted();
      if (pendingControls.get(key) !== operation) return { state: "obsolete" };
      pendingControls.delete(key);
      operation.accepted = true;
      useSessionStore.getState().acceptWikiJob({ ...card, state_version: operation.version }, generation, operation.order);
      return accepted();
    });
    const result = await deadline.wait(post);
    if (result) return result;
    throw new Error(`${name} timed out after 30 seconds.`);
  } catch (failure) {
    if (!current()) return { state: "obsolete" };
    if (operation.accepted) return accepted();
    if (failure instanceof WikiControlRejection) {
      if (sessionCurrent(sessionId, deletedAtStart)) void refreshWikiJobs(sessionId).catch(() => {});
      throw failure;
    }
    const reason = errorMessage(failure, "Connection lost.");
    throw new Error(`${reason} Acceptance is unconfirmed.`);
  } finally { deadline.finish(); }
}

export function useWikiJobControl(sessionId: string, card: WikiJobCard) {
  const page = useSyncExternalStore(useSessionStore.subscribe, () => controlObservation);
  const key = JSON.stringify([page, sessionId, card.vault_id, card.job_id, card.attempt]);
  const subscribe = useCallback((notify: () => void) => {
    const view = views.get(key) ?? { listeners: new Set<() => void>(), feedback: idle };
    views.set(key, view);
    view.listeners.add(notify);
    return () => {
      view.listeners.delete(notify);
      if (!view.listeners.size) views.delete(key);
    };
  }, [key]);
  const feedback = useSyncExternalStore(subscribe, () => views.get(key)?.feedback ?? idle);
  const awaitingCard = useSessionStore((state) => awaitingConfirmation(state, sessionId, card));

  const submit = async (action: ControlAction, options?: ControlScope) => {
    const view = views.get(key);
    if (!view || view.feedback.busy || page !== controlObservation) return;
    const before = view.feedback;
    try {
      await controlWikiJob(sessionId, card, action, options, view);
    } catch (failure) {
      if (page === controlObservation && (before === view.feedback || view.feedback.submitting)) publish(view, {
        busy: false, error: errorMessage(failure, "Could not update the task."),
        unconfirmed: view.feedback.busy && !(failure instanceof WikiControlRejection),
      });
    }
  };
  return { ...feedback, receipt: feedback.receipt ?? feedback.submitting, submit, awaitingCard };
}

type JobIdentity = Pick<WikiJobCard, "job_id" | "vault_id">;

class WikiJobReadError extends Error {
  readonly status: number;
  constructor(message: string, status: number) { super(message); this.status = status; }
}

async function readJob<T>(card: JobIdentity, suffix: string, query: URLSearchParams, signal?: AbortSignal): Promise<T> {
  const scope = readScope();
  const { response, data } = await readJson(`${API}/api/wiki/jobs/${encodeURIComponent(card.job_id)}/${suffix}?${query}`, scope, signal);
  if (!scopeIsCurrent(scope) || signal?.aborted) throw new RetiredWikiRead();
  if (!response.ok) {
    const detail = data && typeof data === "object" && "detail" in data ? data.detail : null;
    throw new WikiJobReadError(typeof detail === "string" ? detail : `Could not read Wiki task (HTTP ${response.status}).`, response.status);
  }
  return data as T;
}

export async function loadWikiJobDetail(card: JobIdentity, attempt: number, offset = 0, signal?: AbortSignal): Promise<WikiJobDetail | null> {
  try {
    const detail = await readJob<WikiJobDetail>(card, "details", new URLSearchParams({ attempt: String(attempt), offset: String(offset) }), signal);
    if (detail.job_id !== card.job_id || detail.vault_id !== card.vault_id || detail.attempt !== attempt) throw new Error("Wiki task detail identity changed.");
    if (!Number.isSafeInteger(detail.state_version) || detail.state_version < 0) throw new Error("Invalid Wiki task detail version.");
    return detail;
  } catch (failure) {
    if (failure instanceof WikiJobReadError && failure.status === 404) return null;
    throw failure;
  }
}

export function loadWikiJobOutput(card: WikiJobCard, attempt: number, receipt: string, view: "history" | "current", start = 0, revision?: string, signal?: AbortSignal): Promise<WikiJobOutput> {
  const query = new URLSearchParams({ attempt: String(attempt), view, start: String(start) });
  if (revision) query.set("expected_revision", revision);
  return readJob(card, `outputs/${encodeURIComponent(receipt)}`, query, signal);
}
