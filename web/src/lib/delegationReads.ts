import { accountFetch } from "./accountFetch";
import { TaskHttpError, taskHttpError } from "./taskHttpError";
import { sessions } from "./sessionList";
import { readDispatchState } from "./sessionDispatch";
import { TaskSnapshotReads } from "./snapshotReads";
import { qualifyPairedSnapshot, type DetailGeneration, type DetailPair } from "./sessionSnapshotFlights";
import { roundKey } from "./delegationState";
import { isDelegation } from "./wsEvents";
import { onSessionForgotten, useSessionStore, type Delegation } from "../stores/sessionStore";

type Work = Pick<Delegation, "delegation_id" | "work_id">;
type Result = { rows: Delegation[]; missing?: TaskHttpError } | { error: unknown };
type Failures = { count: number; warning?: string };
function failure(previous: Failures | undefined, error: unknown): Failures {
  const count = (previous?.count ?? 0) + 1;
  const message = error instanceof TaskHttpError ? error.message : "Delegation status could not be confirmed.";
  return { count, warning: count >= 3 ? message : undefined };
}
type Lifetime = ReturnType<typeof sessions.observe>;
interface Demand {
  lifetime: Lifetime; work?: Work; pair?: DetailPair; confirmation?: Work;
  status?: (warning?: string) => void;
  cancelReplacement?: () => void;
  finish: (rows: Delegation[] | null, error?: unknown) => void;
  cancelled: Promise<null>; cancel: () => void;
}
interface Flight {
  target?: string; fresh: boolean;
  start: ReturnType<typeof useSessionStore.getState>; lifetime: Lifetime;
  order: ReturnType<TaskSnapshotReads["begin"]>; controller: AbortController;
  generation?: DetailGeneration;
  response: Promise<Result>; users: Set<Demand>; startedWith: Set<Demand>;
  settled: boolean; published: boolean;
}

// Only observation/scheduling state lives here. The store owns all round facts.
const pending = new TaskSnapshotReads();
const coordinators = new Map<string, DelegationReads>();

// Only an open list needs invalidations. Exact history and collection replies
// update the store without generating new WS demand.
type WindowListener = (sessionId: string, key: string, phase: "started" | "finished") => void;
const windows = new Set<WindowListener>();

export function onDelegationWindowChange(listener: WindowListener) {
  windows.add(listener);
  return () => { windows.delete(listener); };
}

export function delegationWindowChanged(sessionId: string, work: Work, phase: "started" | "finished") {
  for (const listener of windows) listener(sessionId, roundKey(work), phase);
}

class DelegationReads {
  private demands = new Set<Demand>();
  private flights = new Set<Flight>();
  private ordinary?: Flight;
  private exact = new Map<string, Flight>();
  private missingFailures = new Map<string, Failures>();
  private timer?: ReturnType<typeof setTimeout>;
  private failures: Failures = { count: 0 };
  private key: string;
  private sessionId: string;

  constructor(key: string, sessionId: string) { this.key = key; this.sessionId = sessionId; }

  current() { return [...this.demands].some((demand) => sessions.current(demand.lifetime.observation)); }

  ownsSession(id: string) { return this.sessionId === id; }

  retire() { for (const demand of [...this.demands]) demand.finish(null); }

  afterControl(work: Work) {
    // Existing readers keep their flight. Only later readers need a new GET.
    this.exact.delete(roundKey(work));
  }

  observe(pair?: DetailPair, work?: Work, status?: Demand["status"], fresh = false, listed = false) {
    let resolve!: (rows: Delegation[] | null) => void, reject!: (error: unknown) => void;
    const done = new Promise<Delegation[] | null>((yes, no) => { resolve = yes; reject = no; });
    if (work) void done.catch(() => {});
    let cancel!: () => void;
    const cancelled = new Promise<null>((yes) => { cancel = () => yes(null); });
    const demand: Demand = {
      lifetime: sessions.observe(this.sessionId), pair, work: fresh ? undefined : work,
      confirmation: fresh ? work : undefined, status, cancelled, cancel,
      finish: (rows, error) => { if (error !== undefined) reject(error); else resolve(rows); this.remove(demand); },
    };
    this.demands.add(demand);
    if (!useSessionStore.getState().token) {
      demand.finish(null);
      return { done, cancel: () => {} };
    }
    const exact = work && this.exact.get(roundKey(work));
    if (exact) this.attach(demand, exact);
    else if (fresh) this.attach(demand, this.start(true, pair?.generation, work));
    else if (work && this.paused(work)) status?.(this.paused(work));
    else if (this.ordinary && sessions.current(this.ordinary.lifetime.observation)) this.attach(demand, this.ordinary);
    else if (this.failures.warning) {
      status?.(this.failures.warning);
      if (!work) demand.finish(null, new Error("Automatic delegation refresh is paused."));
    } else if (listed) this.schedule();
    else if (!work || this.timer === undefined) this.attach(demand, this.start(false, pair?.generation));
    return { done, cancel: () => demand.finish(null) };
  }

  private remove(demand: Demand) {
    if (!this.demands.delete(demand)) return;
    demand.cancelReplacement?.();
    demand.cancel(); demand.lifetime.finish();
    for (const flight of this.flights) this.abortUnused(flight);
    if (demand.work) {
      const key = roundKey(demand.work);
      if (![...this.demands].some((d) => d.work && roundKey(d.work) === key)) this.missingFailures.delete(key);
    }
    if (!this.demands.size) {
      if (this.timer !== undefined) clearTimeout(this.timer);
      this.timer = undefined;
      if (coordinators.get(this.key) === this) coordinators.delete(this.key);
    }
  }

  private abortUnused(flight: Flight) {
    if ([...flight.users].some((user) => this.demands.has(user))) return;
    // The coordinator can outlive one flight, for example when a forced
    // read still has a reader. Withdraw admission before abort can settle.
    if (this.ordinary === flight) this.ordinary = undefined;
    if (flight.target && this.exact.get(flight.target) === flight) this.exact.delete(flight.target);
    if (!flight.settled) flight.controller.abort();
  }

  private paused(work: Work) {
    return this.missingFailures.get(roundKey(work))?.warning;
  }

  private start(fresh = false, generation?: DetailGeneration, work?: Work): Flight {
    if (!work && this.timer !== undefined) { clearTimeout(this.timer); this.timer = undefined; }
    const start = useSessionStore.getState();
    const lifetime = sessions.observe(this.sessionId, start);
    const controller = new AbortController();
    const target = work && roundKey(work);
    const suffix = work ? `/${encodeURIComponent(work.delegation_id)}/rounds/${encodeURIComponent(work.work_id!)}` : "";
    const response = accountFetch(`${window.location.origin}/api/sessions/${encodeURIComponent(this.sessionId)}/delegations${suffix}`, {
      headers: { Authorization: `Bearer ${start.token}` }, signal: AbortSignal.any([controller.signal, AbortSignal.timeout(30_000)]),
    }).then(async (res) => {
      if (target && res.status === 404) return { rows: [], missing: await taskHttpError(res, "Delegation status could not be confirmed") };
      if (!res.ok) throw await taskHttpError(res, "Delegation status could not be confirmed");
      const value: unknown = await res.json();
      const rows = target ? [value] : value;
      if (!Array.isArray(rows) || rows.some((row) => !isDelegation(row) ||
          row.parent_session_id !== this.sessionId || (target && roundKey(row) !== target))) {
        throw new Error("Could not read delegations.");
      }
      return { rows: rows as Delegation[] };
    }).catch((error: unknown) => ({ error }));
    const flight: Flight = { start, lifetime, controller, generation, response, target, fresh, order: pending.begin(this.sessionId),
      users: new Set(), startedWith: new Set(this.demands), settled: false, published: false };
    this.flights.add(flight);
    if (target) this.exact.set(target, flight);
    else if (!fresh) this.ordinary = flight;
    // Detail qualification is consumer-local and never holds up transport or
    // the next card refresh. Keep ordering until those consumers settle.
    void response.then((result) => {
      flight.settled = true;
      if (this.ordinary === flight) this.ordinary = undefined;
      if (target && this.exact.get(target) === flight) this.exact.delete(target);
      if (!target && !controller.signal.aborted && sessions.current(lifetime.observation) && flight.order.claim("health")) {
        this.failures = "error" in result ? failure(this.failures, result.error) : { count: 0 };
      }
      this.release(flight);
    });
    for (const demand of this.demands) {
      if (demand.work && (!target || roundKey(demand.work) === target)) this.attach(demand, flight);
    }
    return flight;
  }

  private attach(demand: Demand, flight: Flight) {
    if (flight.users.has(demand)) return;
    flight.users.add(demand);
    void (async () => {
      try {
        const detail = demand.pair ? await Promise.race([demand.pair.accepted.catch(() => null), demand.cancelled]) : undefined;
        if (!this.demands.has(demand)) return;
        const generation = demand.pair?.generation() ?? (detail?.dispatch_state ? readDispatchState(detail.dispatch_state)?.generation : undefined);
        const qualify = () => qualifyPairedSnapshot(demand.lifetime.observation, flight.lifetime.observation, generation, flight.generation);
        const qualification = qualify();
        if (demand.pair && !detail || qualification === "obsolete") { demand.finish(null); return; }
        if (qualification === "new-generation") {
          flight.users.delete(demand);
          this.abortUnused(flight); this.release(flight);
          const next = coordinator(this.sessionId).observe();
          demand.cancelReplacement = next.cancel;
          try { demand.finish(await next.done); }
          catch (error) { demand.finish(null, error); }
          return;
        }
        const result = await Promise.race([flight.response, demand.cancelled]);
        if (!result || !this.demands.has(demand)) return;
        if (qualify() !== "current") { demand.finish(null); return; }
        const target = flight.target;
        if ("error" in result) {
          if (target && !flight.published && flight.order.claim("health:" + target)) {
            this.missingFailures.set(target, failure(this.missingFailures.get(target), result.error));
            flight.published = true;
          }
          if (demand.work) demand.status?.(this.paused(demand.work) ?? this.failures.warning);
          else demand.finish(null, result.error);
          return;
        }
        const latest = flight.order.claim(target ?? "collection");
        // One eligible consumer authorizes the shared result's single merge.
        // Other consumers still independently qualify and decide their demand.
        if (!flight.published) {
          this.publish(flight, result.rows, latest);
          flight.published = true;
        }
        const work = demand.work ?? demand.confirmation;
        if (!work) { demand.finish(result.rows); return; }
        // A newer WS update can preserve a row across an exact 404. That
        // preserves the live state, but the explicit read still failed.
        if (demand.confirmation && result.missing) {
          demand.finish(null, result.missing);
          return;
        }
        const key = roundKey(work);
        const match = useSessionStore.getState().delegations[this.sessionId]?.find((row) => roundKey(row) === key);
        if (match && match.state !== "running") {
          demand.status?.();
          demand.finish([match]);
          return;
        }
        if (!latest || (!target && !flight.startedWith.has(demand))) {
          if (demand.confirmation) demand.finish(null);
          return;
        }
        if (!target && !result.rows.some((row) => roundKey(row) === key)) {
          if (this.paused(work) && !flight.fresh) return;
          this.attach(demand, this.exact.get(key) ?? this.start(false, undefined, work));
          return;
        }
        if (result.missing) {
          demand.status?.(result.missing.message);
          if (!match) demand.finish(null);
          return;
        }
        this.missingFailures.delete(key);
        if (demand.confirmation && match) this.failures = { count: 0 };
        demand.status?.(match ? undefined : "Delegation status could not be confirmed.");
        if (demand.confirmation || !match) demand.finish(match ? result.rows : null);
      } finally {
        flight.users.delete(demand);
        this.release(flight);
        this.schedule();
      }
    })();
  }

  private publish(flight: Flight, rows: Delegation[], latest: boolean) {
    const baseline = flight.start.delegations[this.sessionId] ?? [];
    const store = useSessionStore.getState();
    const live = new Map(store.delegations[this.sessionId]?.map((row) => [roundKey(row), row]));
    const accepted = rows.filter((row) => {
      const key = roundKey(row);
      if (latest && flight.order.claim(key)) {
        flight.order.claim("health:" + key);
        return true;
      }
      // Older successes can only advance an existing active round. Never
      // reintroduce a confirmed absence or overwrite a later delivery.
      return row.state !== "running" && live.get(key)?.state === "running";
    });
    if (flight.target) {
      flight.order.claim("health:" + flight.target);
      const original = baseline.filter((row) => roundKey(row) === flight.target);
      store.setDelegations(this.sessionId, accepted, original, !latest, null);
      return;
    }
    const observed = new Set([...this.demands].flatMap((demand) => {
      const work = demand.work ?? demand.confirmation;
      return work ? [roundKey(work)] : [];
    }));
    const previous = new Set(flight.start.delegationWindow[this.sessionId]);
    const listed = new Set(rows.map(roundKey));
    const updated = new Set(accepted.map(roundKey));
    const covered = baseline.filter((row) => {
      const key = roundKey(row);
      if (listed.has(key)) return updated.has(key);
      // Leaving the window cannot evict a more recent exact observation.
      return latest && previous.has(key) && !observed.has(key) && flight.order.claim(key);
    });
    store.setDelegations(this.sessionId, accepted, covered, !latest, [...listed]);
  }

  private release(flight: Flight) {
    if (!flight.settled || flight.users.size) return;
    flight.order.finish(); flight.lifetime.finish(); this.flights.delete(flight);
  }

  private schedule() {
    const ready = (d: Demand) => d.work && !this.paused(d.work) && !this.exact.has(roundKey(d.work));
    if (this.ordinary || this.timer !== undefined || this.failures.warning || ![...this.demands].some(ready)) return;
    this.timer = setTimeout(() => {
      this.timer = undefined;
      for (const demand of [...this.demands]) {
        if (demand.work && !sessions.current(demand.lifetime.observation)) demand.finish(null);
      }
      if ([...this.demands].some(ready)) this.start();
    }, 2000);
  }
}

const scopeKey = (sessionId: string) => JSON.stringify([sessionId, sessions.capture().scope]);

onSessionForgotten((deletedId) => {
  for (const reads of [...coordinators.values()]) {
    if (reads.ownsSession(deletedId)) reads.retire();
  }
});

export function delegationControlFinished(sessionId: string, work: Work) {
  coordinators.get(scopeKey(sessionId))?.afterControl(work);
}

function coordinator(sessionId: string) {
  const key = scopeKey(sessionId);
  let reads = coordinators.get(key);
  if (reads && !reads.current()) { reads.retire(); reads = undefined; }
  if (!reads) { reads = new DelegationReads(key, sessionId); coordinators.set(key, reads); }
  return reads;
}

/** One-shot hydration shares transport, retaining its accepted-detail gate. */
export function observeDelegations(sessionId: string, pair?: DetailPair, options?: { fresh?: boolean }) {
  return coordinator(sessionId).observe(pair, undefined, undefined, options?.fresh);
}

/** Exact-work demand ends independently of other cards or the server's work. */
export function watchDelegation(sessionId: string, work: Work, status: NonNullable<Demand["status"]>, listed = false) {
  return coordinator(sessionId).observe(undefined, work, status, false, listed);
}

/** Confirmation starts after the control, even with an older GET in flight. */
export function refreshDelegations(sessionId: string, work?: Work) {
  return coordinator(sessionId).observe(undefined, work, undefined, true);
}
