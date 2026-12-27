import { IconRefresh } from "@tabler/icons-react";
import { useLayoutEffect, useRef, useState } from "react";
import type { components } from "../api/contracts";
import { accountFetch } from "../lib/accountFetch";
import { RequestDeadline } from "../lib/requestDeadline";
import { useSessionStore } from "../stores/sessionStore";

type Snapshot = components["schemas"]["QuotaSnapshot"];
type Source = components["schemas"]["QuotaSource"];
type Opening = { token: string; account: number; page: number; deny: (value: boolean) => void };
const endpoint = location.origin + "/api/usage/quotas";
const period = 5000;
const reasons = {
  unverified: "Sign-in unverified", api_key: "Not applicable to API keys",
  not_provided: "Not provided", failed: "Refresh failed",
};
const stamp = (seconds: number) => new Date(seconds * 1000).toLocaleString(undefined, {
  month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
});
const percent = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });

function QuotaCard({ source, name, now }: { source: Source; name: string; now: number }) {
  const windows = source.windows.filter(w => w.reset_at == null || now < w.reset_at);
  const reset = windows.length < source.windows.length || source.status === "expired" || source.status === "partial";
  const stale = source.status === "stale" || (source.sampled_at != null && now >= source.sampled_at + 300);
  return <article className="min-w-0 space-y-2 rounded-xl border border-gray-200 p-3 [overflow-wrap:anywhere]">
    <div className="flex flex-wrap items-baseline justify-between gap-1">
      <h3 className="font-medium">{name}</h3>
      {source.sampled_at != null && <span className="text-xs text-gray-600">Read {stamp(source.sampled_at)}</span>}
    </div>
    {windows.map((w, i) => <div className="space-y-1" key={i}>
      <div className="flex flex-wrap items-baseline justify-between gap-1">
        <span>{w.pool} {w.window}</span>
        {w.remaining_pct != null && <strong className="tabular-nums">{percent.format(w.remaining_pct)}%</strong>}
      </div>
      {w.remaining_pct != null && <div className="h-1.5 overflow-hidden rounded-full bg-gray-100">
        <div className={stale ? "h-full bg-gray-400" : "h-full bg-primary-500"} style={{ width: w.remaining_pct + "%" }} />
      </div>}
      {w.reset_at != null && <p className="text-xs text-gray-600">Resets {stamp(w.reset_at)}</p>}
      {w.limited && <p>Limit reached</p>}
    </div>)}
    {!reset && source.ordinary_allowed != null &&
      <p>{source.ordinary_allowed ? "Included usage allowed" : "Included usage limited"}</p>}
    {reset && <p>Window ended · refresh for a new reading</p>}
    {stale && <p className="text-amber-800">Stale reading</p>}
    {source.reason ? <p>{reasons[source.reason]}</p> :
      !windows.length && !reset && source.ordinary_allowed == null && <p>No reading</p>}
    {source.exit_failed ? <p>Could not verify process exit. Contact the administrator.</p> :
      source.busy ? <p>Quota checks busy · try again later</p> :
      source.retry_after > 0 && <p>Retry in {source.retry_after}s</p>}
  </article>;
}

export function QuotaPanel({ token, account, page, deny }: Opening) {
  const [view, setView] = useState<Snapshot | null>(null);
  const [failed, setFailed] = useState(false);
  const [unconfirmed, setUnconfirmed] = useState(false);
  const [pending, setPending] = useState(false);
  const refresh = useRef(() => {});

  useLayoutEffect(() => {
    const headers = { Authorization: "Bearer " + token };
    let get: RequestDeadline | undefined;
    let post: RequestDeadline | undefined;
    let current: Snapshot | undefined;
    let interval: ReturnType<typeof setInterval> | undefined;
    let expiry: ReturnType<typeof setTimeout> | undefined;
    const valid = () => {
      const state = useSessionStore.getState();
      return !document.hidden && state.accountGeneration === account && state.token === token &&
        state.mainView === "usage" && state.usageGeneration === page;
    };
    function publish(snapshot: Snapshot, started: number) {
      // Use server time and include time spent waiting for the body. Never
      // extend a reset or freshness boundary by the polling interval.
      const now = snapshot.now + Math.max(0, Date.now() - started) / 1000;
      const elapsed = Math.floor(now - snapshot.now);
      setView({ now, sources: snapshot.sources.map(s =>
        ({ ...s, retry_after: Math.max(0, s.retry_after - elapsed) })) });
      const deadlines = snapshot.sources.flatMap(s => [
        s.sampled_at == null ? null : s.sampled_at + 300, ...s.windows.map(w => w.reset_at),
        s.retry_after > elapsed ? snapshot.now + elapsed + 1 : null,
      ]);
      const next = Math.min(...deadlines.filter((n): n is number => n != null && n > now));
      clearTimeout(expiry);
      if (next - now <= 300) {
        expiry = setTimeout(() => publish(snapshot, started), Math.ceil((next - now) * 1000));
      }
    }
    async function read(open = false) {
      if (get || !valid()) return;
      const started = Date.now();
      const request = get = new RequestDeadline(period);
      try {
        const res = await request.wait(accountFetch(endpoint, { headers, cache: "no-store", signal: request.signal }));
        if (request !== get || !valid()) return;
        if (res?.status === 401 || res?.status === 403) return deny(true);
        if (!res?.ok) throw Error();
        const snapshot = await request.wait<Snapshot>(res.json());
        if (request !== get || !valid()) return;
        if (!snapshot) throw Error();
        current = snapshot;
        setUnconfirmed(false);
        publish(snapshot, started);
        setFailed(false);
        if (open && snapshot.sources.some(s => s.can_refresh && s.needs_refresh)) void send("open");
      } catch {
        if (get === request && valid()) {
          clearTimeout(expiry);
          current = undefined;
          setUnconfirmed(false);
          setView(null);
          setFailed(true);
        }
      } finally {
        request.finish();
        if (get === request) get = undefined;
      }
    }
    async function send(mode: "manual" | "open") {
      if (post || !valid()) return;
      const request = post = new RequestDeadline();
      const original = current;
      setPending(true);
      setUnconfirmed(false);
      try {
        const res = await request.wait(accountFetch(endpoint + "/refresh", {
          method: "POST", headers: { ...headers, "Content-Type": "application/json" },
          body: JSON.stringify({ mode }), signal: request.signal,
        }));
        if (post !== request || !valid()) return;
        if (res?.status === 401 || res?.status === 403) {
          post = undefined;
          return deny(true);
        }
        if (!res?.ok) throw Error();
        const receipt = await request.wait<components["schemas"]["QuotaRefresh"]>(res.json());
        if (post !== request || !valid()) return;
        if (!Array.isArray(receipt?.operations)) throw Error();
      } catch {
        // A new GET can represent a different login even with identical labels.
        if (post === request && valid() && original && original === current) setUnconfirmed(true);
      } finally {
        request.finish();
        if (post === request && valid()) {
          post = undefined;
          setPending(false);
          get?.finish();
          get = undefined;
          void read();
        }
      }
    }
    function stop() {
      clearInterval(interval);
      clearTimeout(expiry);
      get?.finish();
      post?.finish();
      get = post = undefined;
      current = undefined;
    }
    function start(open: boolean) {
      if (!valid()) return;
      void read(open);
      interval = setInterval(() => void read(), period);
    }
    function revalidate() {
      stop();
      setPending(false);
      setUnconfirmed(false);
      setFailed(false);
      setView(null);
      start(false);
    }
    refresh.current = () => void send("manual");
    const unsubscribe = useSessionStore.subscribe((state, previous) => {
      if (state.credentialGeneration !== previous.credentialGeneration ||
        (state.credentials !== previous.credentials && previous.credentials.some(old =>
          old.backend === "codex" && !old.needs_reconnect && !state.credentials.some(row =>
            row.id === old.id && row.status === "active" && !row.needs_reconnect)))) {
        revalidate();
      }
    });
    document.addEventListener("visibilitychange", revalidate);
    start(true);
    return () => {
      unsubscribe();
      document.removeEventListener("visibilitychange", revalidate);
      stop();
    };
  }, [account, page, token, deny]);

  const counts = new Map<string, number>();
  return <section aria-label="Subscription quotas" className="space-y-2">
    <div className="flex flex-wrap items-center justify-between">
      <h2 className="font-semibold">Subscription remaining</h2>
      <button className="flex items-center gap-1 rounded-md p-2 hover:bg-gray-100" aria-label="Refresh quotas"
        disabled={pending || !view?.sources.some(s => s.can_refresh && !s.busy && !s.retry_after)}
        onClick={() => refresh.current()}>
        <IconRefresh size={15} className={pending ? "animate-spin" : ""} /> Refresh quotas
      </button>
    </div>
    {unconfirmed && <p role="alert">Quota refresh could not be confirmed.</p>}
    {failed ? <p role="alert">Quotas temporarily unavailable.</p> : !view ? <p>Checking quotas…</p> :
      <div className="grid gap-3 @lg:grid-cols-2">
        {view.sources.map((source, index) => {
          const backend = source.backend === "codex" ? "Codex" : "AGY";
          let name = backend + " · " + (source.shared ? "Shared" : source.label);
          if (!source.shared && view.sources.filter(s => !s.shared && s.label === source.label).length > 1) {
            const n = (counts.get(name) ?? 0) + 1;
            counts.set(name, n);
            name += " (" + n + ")";
          }
          return <QuotaCard key={index} source={source} name={name} now={view.now} />;
        })}
      </div>}
  </section>;
}
