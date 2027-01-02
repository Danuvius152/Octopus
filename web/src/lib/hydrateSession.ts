import { accountFetch as fetch } from "./accountFetch";
import { TaskHttpError, taskHttpError } from "./taskHttpError";
import { bgTaskOutputOwner } from "./bgTaskOutput";
import { bgTaskPreviewText, captureStreamingRead, useSessionStore, type SessionInfo, type StreamingReadBasis } from "../stores/sessionStore";
import { applyTranscript } from "./transcript";
import { readActiveAttempt, readDispatchState } from "./sessionDispatch";
import { isSelectedChat, sessions, type SessionObservation } from "./sessionList";
import { observeDelegations } from "./delegationReads";
import { qualifyPairedSnapshot, SessionSnapshotFlights, type DetailGeneration, type DetailPair, type SnapshotStart } from "./sessionSnapshotFlights";
import { SnapshotReads, TaskSnapshotReads } from "./snapshotReads";
import { decodeWsEvent } from "./wsEvents";
import { isRootCommit, isRootPreview } from "./rootText";
import { readAttemptIdentity, sameAttempt } from "./toolIdentity";
import type { BgTaskResponse } from "../api";
import type { BgTask, PendingQuestion, SubagentRun } from "../stores/sessionStore";

const API = window.location.origin;

/** Fields `GET /api/sessions/{id}` adds on top of SessionInfo. */
const DETAIL_ONLY_FIELDS = [
  "messages",
  "thinking_previews",
  "root_text_preview",
  "root_text_commit",
  "root_text_recheck",
  "active_attempt",
  "dispatch_state",
  "context_state",
  "context_generation",
  "context_pending",
  "pending_questions",
  "subagents",
  "next_message_seq",
  "oldest_loaded_seq",
  "has_more_messages",
] as const;

/** `GET /api/sessions/{id}` returns a SessionInfo superset — drop the
 * detail-only fields so the sidebar list holds a clean SessionInfo. */
export function sessionInfoFromDetail(detail: Record<string, unknown>): SessionInfo {
  const info = { ...detail };
  for (const field of DETAIL_ONLY_FIELDS) delete info[field];
  return info as unknown as SessionInfo;
}

/** Make sure `sessionId` is in the sidebar list.
 *
 * Sessions created server-side — an application's build session, a delegation
 * child, a fork — exist before any client hears about them, and the list is
 * only fetched on mount and on reconnect. Without this, opening one shows a
 * transcript the sidebar and chat header can't name. No-op when it's already
 * there.
 */
export async function hydrateSession(sessionId: string): Promise<void> {
  const store = useSessionStore.getState();
  if (!sessionId || !store.token) return;
  if ([...store.sessions, ...store.archivedSessions].some((s) => s.id === sessionId)) return;
  try {
    await observeSession(sessionId, "metadata").done;
  } catch {
    // The mount fetch / reconnect refetch will pick it up.
  }
}

const detailReads = new SnapshotReads();
type Detail = Record<string, unknown>;
type DetailResult = { data: Detail } & NonNullable<ReturnType<typeof applySessionSnapshot>>;
type SessionReadPurpose = "complete" | "detail" | "metadata" | "root";
interface DetailSnapshot {
  response: Promise<Detail>;
  finish: () => void;
  publish: (data: Detail, dispatch: ReturnType<typeof readDispatchState>) => DetailResult | null;
  reportFailure: (error: unknown) => void;
  generation: DetailGeneration;
  confirmations: () => SessionSnapshotFlights<DetailSnapshot>;
}
const detailFlights = new SessionSnapshotFlights<DetailSnapshot>();

function sameDispatchObservation(start: SnapshotStart, store: ReturnType<typeof useSessionStore.getState>, sessionId: string) {
  return start.accountGeneration === store.accountGeneration &&
    start.dispatchGeneration === store.dispatchGeneration &&
    store.dispatchStates[sessionId] === start.dispatchStates[sessionId] &&
    store.executionObservations[sessionId] === start.executionObservations[sessionId];
}

function issueDetail(sessionId: string, purpose: SessionReadPurpose, start: SnapshotStart,
  observation: SessionObservation, signal: AbortSignal): DetailSnapshot {
  const metadata = purpose === "metadata";
  const read = metadata ? undefined : detailReads.begin(sessionId);
  const streamingBasis = metadata ? undefined : captureStreamingRead(sessionId);
  if (!metadata && purpose !== "root") useSessionStore.getState().setTranscriptReadError(sessionId, null, start);
  const response: Promise<Detail> = fetch(`${API}/api/sessions/${encodeURIComponent(sessionId)}${metadata ? "/info" : "?view=browser"}`, {
    headers: { Authorization: `Bearer ${start.token}` }, signal,
  }).then(async (res) => {
    if (!res.ok) throw new Error(`Could not load session ${metadata ? "information" : "state"} (HTTP ${res.status}).`);
    return res.json();
  });
  let result: DetailResult | null | undefined;
  let generation: string | undefined;
  let reported = false;
  let confirmations: SessionSnapshotFlights<DetailSnapshot> | undefined;
  let claimed = false;
  const onInvalidDispatch = !metadata && purpose !== "root"
    ? (reason: string) => {
        const store = useSessionStore.getState();
        if (!sameDispatchObservation(start, store, sessionId)) return;
        if (claimed) store.setTranscriptReadError(sessionId, reason, start);
      }
    : undefined;
  return {
    response, finish: () => read?.finish(), generation: () => generation,
    confirmations: () => confirmations ??= new SessionSnapshotFlights<DetailSnapshot>(),
    publish: (data, dispatch) => {
      if (result !== undefined) return result;
      if (metadata) {
        result = sessions.metadata(data as unknown as SessionInfo, observation) ?
          { data, needsExecutionConfirmation: false } : null;
      } else {
        claimed = read!.claim();
        const applied = applySessionSnapshot(sessionId, data, start, !claimed, streamingBasis, dispatch, onInvalidDispatch);
        result = applied ? { data, ...applied } : null;
        if (result) {
          sessions.detail(sessionInfoFromDetail(data), observation, dispatch);
          generation = dispatch?.generation;
        }
      }
      return result;
    },
    reportFailure: (error) => {
      if (!read || reported) return;
      reported = true;
      const store = useSessionStore.getState();
      if (!sameDispatchObservation(start, store, sessionId)) return;
      store.setDispatchUnavailable(sessionId, true, start);
      if (read.claim()) store.setTranscriptReadError(sessionId,
        error instanceof Error ? error.message : String(error), start);
    },
  };
}

interface SessionRead { done: Promise<Detail | null>; cancel: () => void }

export function observeSession(sessionId: string, purpose: SessionReadPurpose = "complete", options?: { fresh?: boolean }): SessionRead {
  return readSession(sessionId, purpose, !options?.fresh && purpose !== "detail");
}

/** Each consumer qualifies independently against the snapshot's original observation. */
function readSession(sessionId: string, purpose: SessionReadPurpose, share: boolean,
  executionConfirmations?: SessionSnapshotFlights<DetailSnapshot>): SessionRead {
  const start = useSessionStore.getState();
  const lease = (executionConfirmations ?? detailFlights).acquire(sessionId, purpose === "root" ? "complete" : purpose, start, share,
    (original, signal) => issueDetail(sessionId, purpose, start, original, signal));
  const { observation, snapshot, original } = lease;
  let confirmation: SessionRead | undefined;
  const done = (async () => {
    try {
      const data = await lease.wait(snapshot.response);
      if (data === undefined || !lease.active()) return null;
      const dispatch = purpose === "metadata" ? null : readDispatchState(data.dispatch_state);
      if (!sessions.current(observation, dispatch?.generation) || !sessions.current(original, dispatch?.generation)) return null;
      const result = snapshot.publish(data, dispatch);
      const detail = result?.data ?? null;
      if (purpose !== "metadata" && detail && start.activeSessionId === sessionId && useSessionStore.getState().activeSessionId === sessionId && typeof detail.agent_id === "string") {
        useSessionStore.getState().setActiveAgentId(detail.agent_id);
      }
      if (purpose !== "root" && result?.needsExecutionConfirmation && !executionConfirmations && lease.active()) {
        // Keep safe history now. One fresh read confirms a target whose live
        // baseline moved. Each original consumer independently owns its lease.
        confirmation = readSession(sessionId, "detail", true, snapshot.confirmations());
        void confirmation.done.catch(() => {});
      }
      return detail;
    } catch (error) {
      if (purpose !== "root" && lease.active() && sessions.current(observation) && sessions.current(original)) {
        snapshot.reportFailure(error);
      }
      throw error;
    } finally {
      lease.release();
    }
  })();
  let delegations: ReturnType<typeof observeDelegations> | undefined;
  let background: ReturnType<typeof observeAuxiliarySnapshot> | undefined;
  if (purpose === "complete") {
    const pair = { accepted: done, generation: snapshot.generation };
    background = observeAuxiliarySnapshot(sessionId, {}, start, pair, share);
    void background.done.catch(() => {});
    delegations = observeDelegations(sessionId, pair, { fresh: !share });
    void delegations.done.catch(() => {});
  }
  return { done, cancel: () => { lease.release(); delegations?.cancel(); confirmation?.cancel(); background?.cancel(); } };
}

export async function loadSessionSnapshot(sessionId: string) {
  return observeSession(sessionId, "detail").done;
}

/** Share any opening/reconnect already reading this view. A failed read
 * leaves the visible omission and the saved row's manual action intact. */
export function recoverRootText(sessionId: string) {
  const start = useSessionStore.getState();
  if (!start.token || !isSelectedChat(sessionId, start)) return;
  const read = readSession(sessionId, "root", true);
  const unsubscribe = useSessionStore.subscribe(state => {
    if (!isSelectedChat(sessionId, state)) read.cancel();
  });
  void read.done.catch(() => {}).finally(unsubscribe);
}

/** Background cards merge against the live records observed before fetch. */
export async function loadBgTaskSnapshot(sessionId: string): Promise<void> {
  await observeSessionAuxiliary(sessionId).done;
}

/** Cancelling a view's observation never cancels the server's job. */
export function observeSessionAuxiliary(sessionId: string, taskId?: string) {
  return observeAuxiliarySnapshot(sessionId, { taskId }, useSessionStore.getState());
}

export function observeBgTaskOutput(task: BgTask) {
  const owner = bgTaskOutputOwner(task);
  let retired = false;
  const current = () => !retired && owner.current();
  const read = observeAuxiliarySnapshot(task.session_id, { outputTask: task },
    useSessionStore.getState(), undefined, false, current);
  const unsubscribe = useSessionStore.subscribe((next, previous) => {
    if (next.connected !== previous.connected || !current()) cancel();
  });
  function cancel() {
    retired = true;
    unsubscribe();
    read.cancel();
  }
  if (!current()) cancel();
  const done = read.done.then((rows) => {
    const row = rows?.[0] as BgTaskResponse | undefined;
    return row && current() ? owner.accept(row) : undefined;
  }).finally(unsubscribe);
  return { done, cancel, current };
}

const pendingBackgroundLists = new Map<string, SessionObservation>();
const bgTaskWindows = new Map<string, { observation: SessionObservation; covered: Set<string> }>();
const mountedBgCards = new Map<string, Map<string, number>>();
const bgCardListeners = new Set<() => void>();

export function subscribeMountedBgCards(listener: () => void) {
  bgCardListeners.add(listener);
  return () => { bgCardListeners.delete(listener); };
}

export function hasMountedBgCard(sessionId: string, taskId: string) {
  return mountedBgCards.get(sessionId)?.has(taskId) ?? false;
}

function currentBgTaskObservation(observation: SessionObservation) {
  return sessions.current(observation) || sessions.initialGenerationCurrent(observation);
}

function currentBgTaskWindow(sessionId: string) {
  const window = bgTaskWindows.get(sessionId);
  return window && currentBgTaskObservation(window.observation) ? window : undefined;
}

useSessionStore.subscribe((next, previous) => {
  // A summary window can be accepted while the same chat is hidden.
  if (next.accountGeneration !== previous.accountGeneration || next.token !== previous.token ||
      next.dispatchGeneration !== previous.dispatchGeneration ||
      next.activeSessionId !== previous.activeSessionId) bgTaskWindows.clear();
  const sessionId = next.activeSessionId;
  if (sessionId && isSelectedChat(sessionId, next) && !isSelectedChat(sessionId, previous)) {
    // Selection may start a fresh list in the same turn.
    void Promise.resolve().then(() => reconcileBgTaskCards(sessionId));
  }
});
sessions.onDeleted((id) => bgTaskWindows.delete(id));

function reconcileBgTaskCards(sessionId: string, taskIds: Iterable<string> | undefined = mountedBgCards.get(sessionId)?.keys()) {
  if (!taskIds) return;
  const state = useSessionStore.getState();
  if (!state.token || state.mainView !== "chat" || (state.activeSessionId !== null && state.activeSessionId !== sessionId)) return;
  const pending = pendingBackgroundLists.get(sessionId);
  if (pending && currentBgTaskObservation(pending)) return;
  const covered = currentBgTaskWindow(sessionId)?.covered;
  for (const taskId of taskIds) {
    const confirmed = covered ? covered.has(taskId) : state.bgTasks[sessionId]?.some((task) => task.id === taskId);
    if (!confirmed && !state.bgTaskReadFailures[sessionId]?.has(taskId)) {
      confirmAuxiliaryTask(sessionId, taskId, "card");
    }
  }
}

/** A mounted reader can see updates to saved return diagnostics outside the list window. */
export function observeBgTaskCard(sessionId: string, taskId: string) {
  const cards = mountedBgCards.get(sessionId) ?? new Map<string, number>();
  if (!mountedBgCards.has(sessionId)) mountedBgCards.set(sessionId, cards);
  const existing = cards.get(taskId) ?? 0;
  cards.set(taskId, existing + 1);
  if (!existing) bgCardListeners.forEach((listener) => listener());
  reconcileBgTaskCards(sessionId, [taskId]);
  return () => {
    const users = cards.get(taskId) ?? 0;
    if (users > 1) cards.set(taskId, users - 1);
    else {
      cards.delete(taskId);
      bgCardListeners.forEach((listener) => listener());
      const pending = taskConfirmations.get(confirmationKey(sessionId, taskId));
      if (pending && !pending.independent) pending.finish();
    }
    if (!cards.size) mountedBgCards.delete(sessionId);
  };
}

// Outstanding reads order replaceable fields and errors. Valid older successes
// may still advance execution or fill output; settled groups retain no domain state.
const auxiliaryReads = new SnapshotReads();
const auxiliaryTaskReads = { success: new TaskSnapshotReads(), outcome: new TaskSnapshotReads() };

// Confirmation owns the request demand and its original observation.
const taskConfirmations = new Map<string, {
  current: () => boolean; dirty: boolean; independent: boolean; completion: boolean;
  resumeIfIdle: () => void; finish: () => void;
}>();
const confirmationKey = (sessionId: string, taskId: string) => JSON.stringify([sessionId, taskId]);

export function isConfirmingBackgroundCompletion(sessionId: string, taskId: string): boolean {
  const demand = taskConfirmations.get(confirmationKey(sessionId, taskId));
  return demand?.completion === true && demand.current();
}

export function confirmAuxiliaryTask(sessionId: string, taskId: string, source: "event" | "completion" | "list" | "retry" | "card"): void {
  const key = confirmationKey(sessionId, taskId);
  const pending = taskConfirmations.get(key);
  if (pending?.current()) {
    if (source !== "card") pending.independent = true;
    if (source === "event" || source === "completion") pending.dirty = true;
    if (source === "completion") pending.completion = true;
    pending.resumeIfIdle();
    return;
  }
  pending?.finish();
  const start = useSessionStore.getState();
  const tasks = start.bgTasks[sessionId];
  if (!start.token ||
      source === "event" && tasks?.some(task => task.id === taskId) ||
      source === "completion" && start.bgTasks[sessionId]?.some(task => task.id === taskId && task.output_preview !== undefined)) return;
  const lifetime = sessions.observe(sessionId, start);
  let read: ReturnType<typeof observeAuxiliarySnapshot> | undefined;
  const demand = {
    current: () => taskConfirmations.get(key) === demand &&
      (sessions.current(lifetime.observation) || sessions.initialGenerationCurrent(lifetime.observation)),
    dirty: false,
    independent: source !== "card",
    completion: source === "completion",
    resumeIfIdle: () => { if (!read) void run(); },
    finish,
  };
  // Chat stays mounted behind other pages. Only a demand still owned
  // exclusively by its cards retires with that view.
  const unsubscribe = source === "card" ? useSessionStore.subscribe((next, previous) => {
    if (!demand.independent && (next.mainView !== previous.mainView ||
        next.activeSessionId !== previous.activeSessionId || next.connected !== previous.connected ||
        !sessions.current(lifetime.observation))) finish();
  }) : undefined;
  function finish() {
    unsubscribe?.();
    if (taskConfirmations.get(key) === demand) taskConfirmations.delete(key);
    read?.cancel();
    lifetime.finish();
  }
  async function run() {
    do {
      demand.dirty = false;
      // Each pass starts after the events it confirms, with a fresh merge baseline.
      const baseline = useSessionStore.getState();
      read = observeAuxiliarySnapshot(sessionId, { taskId }, baseline, undefined, false, demand.current);
      await read.done.catch(() => {}); // Existing auxiliary error/retry UI owns failures.
      read = undefined;
      // Establishing the first service preserves the demand and retires the old read.
      demand.dirty ||= baseline.dispatchGeneration !== useSessionStore.getState().dispatchGeneration;
    } while (demand.dirty && demand.current());
    finish();
  }
  taskConfirmations.set(key, demand);
  demand.resumeIfIdle();
}

type AuxiliaryResult = { rows: unknown[] } | { error: unknown };
interface AuxiliarySnapshot {
  response: Promise<AuxiliaryResult>;
  generation?: DetailGeneration;
  publish: (result: AuxiliaryResult) => void;
  finish: () => void;
}
const auxiliaryFlights = new SessionSnapshotFlights<AuxiliarySnapshot>();
type AuxiliaryTarget = { taskId?: string } | { outputTask: BgTask };

function issueAuxiliarySnapshot(sessionId: string, target: AuxiliaryTarget, start: SnapshotStart,
  signal: AbortSignal, original: SessionObservation, generation?: DetailGeneration): AuxiliarySnapshot {
  const outputTask = "outputTask" in target ? target.outputTask : undefined;
  const taskId = "outputTask" in target ? target.outputTask.id : target.taskId;
  const read = taskId ? undefined : auxiliaryReads.begin(sessionId);
  const taskRead = auxiliaryTaskReads.success.begin(sessionId);
  // A failed detail can own its task's Retry while older successes still fill data.
  const taskOutcome = auxiliaryTaskReads.outcome.begin(sessionId);
  let settleList: (() => void) | undefined;
  if (!taskId) {
    pendingBackgroundLists.set(sessionId, original);
    settleList = () => {
      if (pendingBackgroundLists.get(sessionId) !== original) return;
      pendingBackgroundLists.delete(sessionId);
      // Mounted cards can still read exact summaries if the paired detail
      // rejected the list. Give any replacement list the first chance to read.
      void Promise.resolve().then(() => {
        if (currentBgTaskObservation(original)) reconcileBgTaskCards(sessionId);
      });
    };
  }
  const finish = () => { settleList?.(); read?.finish(); taskRead.finish(); taskOutcome.finish(); };
  if (read) useSessionStore.getState().setSessionAuxiliaryError(sessionId, null);
  const label = "background task details";
  const path = outputTask ? "bg-tasks" : "bg-task-summaries";
  const suffix = taskId ? `/${encodeURIComponent(taskId)}` : "";
  const response: Promise<AuxiliaryResult> = fetch(`${API}/api/sessions/${encodeURIComponent(sessionId)}/${path}${suffix}`, {
    headers: { Authorization: `Bearer ${start.token}` }, signal,
  }).then(async (res) => {
    if (!res.ok) throw await taskHttpError(res, taskId && !outputTask ? "Could not read summary" : `Could not refresh ${label}`);
    const data: unknown = await res.json();
    if (taskId && (!data || typeof data !== "object" || !("id" in data) || data.id !== taskId ||
        !("session_id" in data) || data.session_id !== sessionId)) {
      throw new Error("Invalid background task detail.");
    }
    const rows: unknown = taskId ? [data] : data;
    if (!Array.isArray(rows)) throw new Error(`Could not read ${label}.`);
    if (!rows.every((row) => {
      if (!row || typeof row !== "object" || typeof row.id !== "string" || row.session_id !== sessionId ||
          typeof row.started_at !== "string" || !["pending", "running", "completed", "failed", "cancelled", "interrupted"].includes(row.status)) return false;
      if (outputTask) return row.started_at === outputTask.started_at &&
        typeof row.stdout === "string" && typeof row.stderr === "string" && typeof row.command === "string";
      return typeof row.output_preview === "string" && typeof row.has_output === "boolean" && typeof row.preview_truncated === "boolean";
    })) throw new Error(`Could not read ${label}.`);
    return rows;
  }).then((rows) => ({ rows }), (error: unknown) => ({ error }));
  let published = false;
  const publish = (result: AuxiliaryResult) => {
    if (published) return;
    published = true;
    // Valid older successes contribute terminal facts and output without
    // replacing a newer snapshot's delivery diagnostics or explicit clearing.
    const ownsError = read?.claim() ?? false;
    const store = useSessionStore.getState();
    if (taskId && !outputTask && taskOutcome.claim(taskId)) {
      currentBgTaskWindow(sessionId)?.covered.add(taskId);
      store.setAuxiliaryTaskFailure(sessionId, taskId, "error" in result
        ? result.error instanceof TaskHttpError ? result.error.message : "Could not read summary"
        : undefined);
    }
    if ("error" in result) {
      if (ownsError) store.setSessionAuxiliaryError(sessionId, `Could not refresh ${label}.`);
      return;
    }
    if (ownsError) store.setSessionAuxiliaryError(sessionId, null);
    if (taskId) {
      const advanceOnly = !taskRead.claim(taskId);
      const basis = start.bgTasks[sessionId]?.find((task) => task.id === taskId) ?? null;
      const current = store.bgTasks[sessionId]?.find((task) => task.id === taskId);
      if (outputTask && current?.started_at !== outputTask.started_at) return;
      const row = result.rows[0] as BgTaskResponse;
      const summary = outputTask ? {
        id: row.id, session_id: row.session_id, command: current?.command ?? outputTask.command,
        description: current ? current.description : outputTask.description,
        started_at: row.started_at, status: row.status, exit_code: row.exit_code, completed_at: row.completed_at,
        truncated: row.truncated, idle_timeout_seconds: row.idle_timeout_seconds, timeout_seconds: row.timeout_seconds,
        stop_reason: row.stop_reason == null ? row.stop_reason : bgTaskPreviewText(row.stop_reason, 120),
        delivery_disposition: row.delivery_disposition,
        delivery_error: row.delivery_error == null ? row.delivery_error : bgTaskPreviewText(row.delivery_error, 160),
      } : result.rows[0] as BgTask;
      store.upsertBgTask(sessionId, summary, basis, advanceOnly);
      if (outputTask && summary.status !== "pending" && summary.status !== "running" &&
          current?.status !== summary.status) {
        confirmAuxiliaryTask(sessionId, taskId, "completion");
      }
      return;
    }

    const failures = store.bgTaskReadFailures[sessionId];
    const rows = result.rows as BgTask[];
    for (const task of rows) {
      if (taskOutcome.claim(task.id) && failures?.has(task.id)) store.setAuxiliaryTaskFailure(sessionId, task.id, undefined);
    }
    const basis = start.bgTasks[sessionId] ?? [];
    store.setBgTasks(sessionId, rows, basis, taskRead.claim);

    if (ownsError) {
      // This window also qualifies subsequent mounts. Once an omitted card
      // is checked, remounting it alone does not issue another request.
      const covered = new Set(rows.map((task) => task.id));
      bgTaskWindows.set(sessionId, { observation: original, covered });
      for (const task of basis) {
        if (!covered.has(task.id) && (task.status === "pending" || task.status === "running")) {
          confirmAuxiliaryTask(sessionId, task.id, "list");
        }
      }
    }
  };
  return { response, generation, publish, finish };
}

function observeAuxiliarySnapshot(
  sessionId: string, target: AuxiliaryTarget, start: SnapshotStart,
  pair?: DetailPair, share = false, current = () => true,
): { done: Promise<unknown[] | null>; cancel: () => void } {
  if (!start.token || !sessions.current(sessions.capture(start))) return { done: Promise.resolve(null), cancel: () => {} };
  const lease = auxiliaryFlights.acquire(sessionId, "background", start, share,
    (original, signal) => issueAuxiliarySnapshot(sessionId, target, start, signal, original, pair?.generation));
  const { snapshot, observation, original } = lease;
  let next: ReturnType<typeof observeAuxiliarySnapshot> | undefined;
  const done = (async () => {
    try {
      // A consumer waits for its own detail, but a changed generation must
      // also be confirmed by the detail issued with the physical request.
      const detail = pair && await lease.wait(pair.accepted.catch(() => null));
      if (pair && !detail) return null;
      const generation = pair?.generation() ?? (detail?.dispatch_state ? readDispatchState(detail.dispatch_state)?.generation : undefined);
      const qualify = () => qualifyPairedSnapshot(observation, original, generation, snapshot.generation);
      if (lease.active() && current() && qualify() === "new-generation") {
        lease.release();
        next = observeAuxiliarySnapshot(sessionId, target, useSessionStore.getState(), pair, share, current);
        return await next.done;
      }
      const result = await lease.wait(snapshot.response);
      if (!result || !lease.active()) return null;
      if (current() && qualify() === "current") {
        snapshot.publish(result);
        if ("rows" in result) return result.rows;
      }
      if ("error" in result) throw result.error;
      return null;
    } finally {
      lease.release();
    }
  })();
  return { done, cancel: () => { lease.release(); next?.cancel(); } };
}

/** Navigation finishes with detail; auxiliary reads own independent errors. */
export async function loadSessionSnapshots(sessionId: string, options?: { fresh?: boolean }) {
  return observeSession(sessionId, "complete", options).done;
}

/** One queue-state and history path for selection, archived viewing and reconnect. */
function applyDispatchAndTranscript(
  sessionId: string, detail: Record<string, unknown>, start: SnapshotStart, advanceOnly: boolean,
  streamingBasis?: StreamingReadBasis,
  predecodedDispatch?: ReturnType<typeof readDispatchState>,
  onInvalidDispatch?: (reason: string) => void,
): { needsExecutionConfirmation: boolean; transcriptApplied: boolean } | null {
  const store = useSessionStore.getState();
  if (start.accountGeneration !== store.accountGeneration) return null;
  let transcriptApplied: boolean | undefined;
  let needsExecutionConfirmation = false;
  if (detail && detail.dispatch_state) {
    const snapshot = predecodedDispatch !== undefined ? predecodedDispatch : readDispatchState(detail.dispatch_state);
    const raw = detail.dispatch_state as { generation?: unknown };
    if (typeof raw.generation === "string" && store.retiredDispatchGenerations.includes(raw.generation)) return null;
    if (!snapshot) {
      if (!sameDispatchObservation(start, store, sessionId)) return null;
      store.setDispatchUnavailable(sessionId, true, start);
      onInvalidDispatch?.("Session queue state could not be confirmed.");
      return null;
    }
    if (start.dispatchGeneration !== store.dispatchGeneration && snapshot.generation !== store.dispatchGeneration) return null;
    // Older successes can fill history/task output without replacing controls.
    if (!advanceOnly) {
      // The same response can save the visible block and replace its attempt.
      // Let history take the latest prefix and selection before retirement.
      // A service restart must instead discard all live previews first.
      const root = store.streamingText[sessionId]?.root_text;
      const active = root && readActiveAttempt(detail.active_attempt, snapshot);
      if (root && active && !sameAttempt(root, active) && snapshot.generation === store.dispatchGeneration) {
        transcriptApplied = applyTranscript(sessionId, detail, streamingBasis);
      }
      needsExecutionConfirmation = !store.applyExecutionSnapshot(sessionId, detail, start, snapshot);
    }
  } else {
    if (start.dispatchGeneration !== store.dispatchGeneration) return null;
    if (!detail || detail.archived !== true) {
      if (!sameDispatchObservation(start, store, sessionId)) return null;
      store.setDispatchUnavailable(sessionId, true, start);
      onInvalidDispatch?.("Session queue state could not be confirmed.");
      return null;
    }
    store.setDispatchUnavailable(sessionId, false, start);
  }
  return { needsExecutionConfirmation, transcriptApplied: transcriptApplied ?? applyTranscript(sessionId, detail, streamingBasis) };
}

/** Reject a retired service before any part of its detail can be rehydrated. */
export function applySessionSnapshot(
  sessionId: string, detail: Record<string, unknown>, start = useSessionStore.getState(),
  advanceOnly = false, streamingBasis?: StreamingReadBasis,
  predecodedDispatch?: ReturnType<typeof readDispatchState>,
  onInvalidDispatch?: (reason: string) => void,
): { needsExecutionConfirmation: boolean } | null {
  if (typeof detail.id === "string" && detail.id !== sessionId) return null;
  const applied = applyDispatchAndTranscript(sessionId, detail, start, advanceOnly, streamingBasis, predecodedDispatch, onInvalidDispatch);
  if (!applied) return null;
  const { needsExecutionConfirmation, transcriptApplied } = applied;
  advanceOnly ||= needsExecutionConfirmation;
  if (transcriptApplied) {
    const candidate = detail.root_text_preview;
    const preview = isRootPreview(candidate) && sameAttempt(candidate.root_text, readAttemptIdentity(detail.active_attempt))
      ? candidate : undefined;
    const commit = detail.root_text_recheck !== true && isRootCommit(detail.root_text_commit) ? detail.root_text_commit : undefined;
    if (preview || commit) useSessionStore.getState().mergeRootText(sessionId, preview, true, commit);
  }
  if (transcriptApplied && Array.isArray(detail.thinking_previews)) {
    for (const candidate of detail.thinking_previews) {
      if (!candidate || typeof candidate !== "object") continue;
      const preview = decodeWsEvent({ ...candidate, type: "assistant_thinking_delta", session_id: sessionId });
      if (preview.kind === "event" && preview.event.type === "assistant_thinking_delta") {
        const { content, runtime_metadata, tool_input } = preview.event;
        useSessionStore.getState().appendStreamingText(sessionId, content, runtime_metadata, tool_input.thinking_block_id);
      }
    }
  }
  advanceOnly ||= !transcriptApplied;
  const store = useSessionStore.getState();
  const snapshotMessages = (detail.messages as { seq?: number }[]) || [];
  if (typeof detail.context_generation === "string" && "context_state" in detail) {
    if (detail.context_pending === undefined || typeof detail.context_pending === "boolean") {
      store.applyContextState(sessionId, detail.context_generation, detail.context_state, start, detail.context_pending ?? false);
    }
  }
  const snapshotHigh = typeof detail.next_message_seq === "number"
    ? detail.next_message_seq - 1 : Math.max(-1, ...snapshotMessages.map((message) => message.seq ?? -1));
  const newerRequests = new Set((store.messages[sessionId] || []).filter((message) =>
    (message.type === "question_request" || message.type === "question_snoozed") && typeof message.seq === "number" && message.seq > snapshotHigh
  ).map((message) => message.tool_use_id));
  // The transcript already retains newer WS rows; their live forms must
  // survive the same older snapshot. A generation change clears live state
  // before this merge, and the store still filters resolved question ids.
  const newerPending = (store.pendingQuestions[sessionId] || []).filter((question) =>
    newerRequests.has(question.question_id));
  const pending = new Map([...(detail.pending_questions as PendingQuestion[] || []), ...newerPending]
    .map((question) => [question.question_id, question]));
  // A persisted interaction can arrive after this snapshot's read even when
  // the original request row was already included. Its seq protects the same
  // question projection; no browser timer or independent version resets it.
  for (const message of store.messages[sessionId] || []) {
    if (message.type !== "question_snoozed" || typeof message.seq !== "number" || message.seq <= snapshotHigh) continue;
    const question = pending.get(message.tool_use_id ?? ""), projection = message.tool_input;
    if (question && projection?.request_id === question.request_id && projection?.attempt_id === question.attempt_id) {
      pending.set(question.question_id, { ...question, deadline: null, snoozed: true });
    }
  }
  if (!advanceOnly) store.setPendingQuestions(sessionId, [...pending.values()]);
  store.setSubagents(sessionId, (detail.subagents as SubagentRun[]) || [], start.subagents[sessionId] || {}, advanceOnly);
  return { needsExecutionConfirmation };
}
