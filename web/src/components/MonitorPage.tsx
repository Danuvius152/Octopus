import { useEffect, useRef, useState, type ReactNode } from "react";
import { IconActivity, IconChevronRight, IconRefresh } from "@tabler/icons-react";
import type { components } from "../api/contracts";
import { accountFetch } from "../lib/accountFetch";
import { useSessionStore } from "../stores/sessionStore";
import { PageHeader } from "./PageHeader";

type Health = components["schemas"]["MonitorHealth"];
type Admission = Health["admission"] | "unknown";
type Details = "failures" | "connectors" | "resources";
const admissionLabels = {
  ready: "Accepting requests", starting: "Starting", stopping: "Stopping", fatal: "Service failed", unknown: "Admission unknown",
};
const categories = { preparation: "Preparation", timeout: "Timeout", authentication: "Authentication", unclassified: "Unclassified" };
const backends = { "claude-code": "Claude Code", codex: "Codex", "antigravity-cli": "Antigravity" };
const resourceLabels: Record<string, string> = {
  server_pss_mb: "Service PSS", engine_process_count: "Engine processes", engine_pss_mb: "Combined engine PSS",
  held_process_count: "Held processes", mcp_sidecar_count: "MCP sidecars", mcp_sidecar_pss_mb: "MCP sidecar PSS",
  db_size_mb: "Database", db_wal_mb: "WAL",
};
const primary = ["server_pss_mb", "engine_pss_mb", "engine_process_count"];
const time = (value?: number | null) => value == null ? "—" : new Date(value * 1000).toLocaleString();
const duration = (ms: number | null) => ms === null ? "—" : ms >= 1000 ? (ms / 1000).toFixed(1) + "s" : ms + "ms";
const pct = (value: number | null) => value === null ? "—" : value.toFixed(1) + "%";
const backend = (name: components["schemas"]["BackendKind"] | null) => name ? backends[name] : "Unattributed";

function useHealth(token: string, generation: number, query: string) {
  const [data, setData] = useState<Health | null>(null);
  const [failure, setFailure] = useState("");
  const [fallback, setFallback] = useState<{ admission: Admission; checked?: number } | null>(null);
  const [loading, setLoading] = useState(false);
  const refresh = useRef<() => void>(() => {});
  useEffect(() => {
    let current: AbortController | null = null;
    let deadline: number | undefined;
    async function read() {
      if (current || document.visibilityState === "hidden") return;
      const controller = new AbortController();
      current = controller;
      const valid = () => {
        const state = useSessionStore.getState();
        return current === controller && state.accountGeneration === generation && state.token === token && state.identity?.is_admin;
      };
      setLoading(true);
      const signal = controller.signal;
      // One budget across headers, body and the optional readiness check.
      deadline = window.setTimeout(() => {
        if (!valid()) return;
        cancel();
        setFailure("Health temporarily unavailable.");
        setFallback(null);
        setLoading(false);
      }, 12000);
      try {
        const res = await accountFetch(location.origin + "/api/monitor/health?" + query, {
          headers: { Authorization: "Bearer " + token }, signal, cache: "no-store",
        });
        if (!valid()) return;
        if (res.status === 401 || res.status === 403) {
          setData(null);
          setFallback(null);
          setFailure("Administrator access required.");
        } else if (res.status === 503) {
          setData(null);
          setFailure("");
          setFallback({ admission: "unknown" });
          const ready = await accountFetch(location.origin + "/ready", { signal, cache: "no-store" });
          if (!valid() || (ready.status !== 200 && ready.status !== 503)) return;
          const { status } = await ready.json();
          if (valid() && (ready.status === 200 ? status === "ready" : ["starting", "stopping", "fatal"].includes(status))) {
            setFallback({ admission: status, checked: Date.now() / 1000 });
          }
        } else {
          if (!res.ok) throw Error();
          const next: Health = await res.json();
          if (!valid()) return;
          setData(next);
          setFailure("");
          setFallback(null);
        }
      } catch {
        if (valid()) {
          setFailure("Health temporarily unavailable.");
          setFallback(null);
        }
      } finally {
        if (valid()) {
          window.clearTimeout(deadline);
          current = null;
          setLoading(false);
        }
      }
    }
    function cancel() {
      window.clearTimeout(deadline);
      current?.abort();
      current = null;
    }
    function visibility() {
      if (document.visibilityState === "hidden") cancel();
      else void read();
    }
    refresh.current = read;
    void read();
    const timer = window.setInterval(read, 5000);
    document.addEventListener("visibilitychange", visibility);
    return () => {
      cancel();
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", visibility);
    };
  }, [generation, token, query]);
  return { data, failure, fallback, loading, refresh };
}

function Table({ headings, children }: { headings: string[]; children: ReactNode }) {
  return <div className="overflow-x-auto rounded-lg border border-gray-200">
    <table className="w-full whitespace-nowrap text-right text-sm tabular-nums">
      <thead className="bg-gray-50 text-xs text-gray-600"><tr>
        {headings.map(label => <th key={label} className="px-3 py-2 font-medium first:text-left">{label}</th>)}
      </tr></thead>
      <tbody className="divide-y divide-gray-100 [&_td]:px-3 [&_td]:py-2.5 [&_td:first-child]:text-left">{children}</tbody>
    </table>
  </div>;
}

function connectorRows(rows: NonNullable<Health["connectors"]>) {
  // Anonymous rows have no durable ID. Only identical readings need a tie-breaker.
  const seen = new Map<string, number>();
  return rows.map(row => {
    if (row.installation !== null) return { row, key: "id:" + row.installation };
    const reading = [row.last_seen, row.n, row.ok_n, row.success_pct, row.avg_ms, row.max_ms, row.legacy_failure_samples].join("/");
    const index = seen.get(reading) ?? 0;
    seen.set(reading, index + 1);
    return { row, key: `unknown:${reading}:${index}` };
  });
}

function Requests({ data }: { data: Health }) {
  if (data.status === "unavailable") return <p>Request history temporarily unavailable.</p>;
  const coverage = data.status === "partial" && <p className="text-xs text-gray-600">Coverage starts {time(data.available_from)}</p>;
  if (!data.requests.length) return <><p>No requests observed in this window.</p>{coverage}</>;
  const separate = { interrupted: "Interrupted", not_executed: "Not executed", record_failed: "Recording failed", unconfirmed: "Unconfirmed" };
  const extra = (Object.keys(separate) as (keyof typeof separate)[]).filter(k => data.requests.some(row => row[k]));
  const observed = data.requests.reduce((sum, row) => sum + row.observed_time, 0);
  return <>
    <Table headings={["Backend", "Decided", "Failed", "Failure rate", "Success P50", "Success P95", "Timed / successful", ...extra.map(k => separate[k])]}>
      {data.requests.map(row => <tr key={backend(row.backend)}>
        <td className="font-medium">{backend(row.backend)}</td><td>{row.decided}</td><td>{row.failed}</td>
        <td className={row.failed ? "text-red-700" : ""}>{pct(row.failure_pct)}</td>
        <td>{duration(row.p50_ms)}</td><td>{duration(row.p95_ms)}</td><td>{row.timed} / {row.success}</td>
        {extra.map(k => <td key={k}>{row[k]}</td>)}
      </tr>)}
    </Table>
    {coverage}
    {data.requests.some(row => !row.decided || row.timed < row.success || !row.timed) &&
      <details className="text-xs text-gray-600">
        <summary className="cursor-pointer">Missing measurements</summary>
        <p>Failure rates require a decided request. Percentiles include only successful requests with recorded durations.</p>
      </details>}
    {observed > 0 && <p>{observed} counted by observation time because no decision time was available.</p>}
  </>;
}

function Gauges({ data, more = false }: { data: Health; more?: boolean }) {
  return <dl className="grid gap-3 sm:grid-cols-3">
    {Object.entries(data.resources).filter(([key]) => primary.includes(key) !== more).map(([key, g]) =>
      <div key={key} className="rounded-lg border border-gray-200 p-3">
        <dt className="text-xs font-medium text-gray-600">{resourceLabels[key]}</dt>
        <dd className="my-1 text-xl font-semibold tabular-nums">
          {g.value === null ? "—" : g.value + (key.endsWith("_mb") ? " MB" : "")}
        </dd>
        <dd className="text-xs text-gray-600">
          {g.sampled_at === null ? (g.status === "unavailable" ? "Reading unavailable" : "No sample yet") : time(g.sampled_at)}
          {g.status === "stale" && <strong className="text-amber-700"> · Stale</strong>}
          {g.limited && " · Limited coverage"}
          {g.value === null && g.sampled_at !== null && " · Reading unavailable"}
        </dd>
      </div>)}
  </dl>;
}

function Collection({ data }: { data: Health }) {
  const c = data.collection;
  return <section className="space-y-2">
    <h2 className="font-semibold">Collection</h2>
    {!data.collecting && <p className="text-amber-700">Metrics storage unavailable</p>}
    {c && <>
      <p className="text-xs text-gray-600">Process started {time(c.started_at)}</p>
      <Table headings={["Event", "Count", "Last occurrence"]}>
        <tr><td>Queue overflows (records)</td><td>{c.dropped}</td><td>{time(c.last_drop_at)}</td></tr>
        <tr><td>Failed write batches</td><td>{c.failed_batches}</td><td>{time(c.last_failure_at)}</td></tr>
        <tr><td>Sample wait timeouts</td><td>{c.sample_timeouts}</td><td>{time(c.last_timeout_at)}</td></tr>
      </Table>
      {c.uncertain_commits > 0 && <p>Unconfirmed commits · {c.uncertain_commits}</p>}
    </>}
  </section>;
}

type Props = { onToggleSidebar?: () => void };
export function MonitorPage(props: Props) {
  const token = useSessionStore(s => s.token);
  const generation = useSessionStore(s => s.accountGeneration);
  const admin = useSessionStore(s => s.identity?.is_admin);
  const [period, setPeriod] = useState<Health["window"]>("24h");
  return token && admin ? <Dashboard key={generation + "/" + period} {...props}
    token={token} generation={generation} period={period} setPeriod={setPeriod} /> : <p>Administrator access required.</p>;
}

function Dashboard({ onToggleSidebar, token, generation, period, setPeriod }: Props & {
  token: string; generation: number; period: Health["window"]; setPeriod: (value: Health["window"]) => void;
}) {
  const [open, setOpen] = useState<Details[]>([]);
  const params = new URLSearchParams({ window: period });
  for (const name of open) params.set(name, "true");
  const { data, fallback, failure, loading, refresh } = useHealth(token, generation, params.toString());
  const admission = failure ? "unknown" : fallback?.admission ?? data?.admission ?? "unknown";
  function toggle(name: Details, title: string) {
    const expanded = open.includes(name);
    return <button aria-expanded={expanded} className="flex items-center gap-1 py-2 font-medium hover:underline"
      onClick={() => setOpen(expanded ? open.filter(k => k !== name) : [...open, name])}>
      <IconChevronRight size={15} className={expanded ? "rotate-90" : ""} />{title}
    </button>;
  }
  return <div className="monitor-page flex h-full min-h-0 flex-col">
    <PageHeader icon={<IconActivity size={15} />} crumbs={["Monitor"]} onToggleSidebar={onToggleSidebar}
      actions={<>
        {(["1h", "24h", "7d", "30d"] as const).map(w =>
          <button key={w} aria-pressed={period === w} onClick={() => setPeriod(w)}
            className="rounded px-1.5 py-1 text-xs hover:bg-gray-100 aria-pressed:bg-gray-200">{w}</button>)}
        <button aria-label="Refresh" disabled={loading} onClick={() => refresh.current()} className="p-1 disabled:opacity-50">
          <IconRefresh size={15} />
        </button>
      </>} />
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto max-w-6xl space-y-6 px-5 py-5 text-sm text-gray-900">
        {failure && <p role="alert">{failure} {data && <>Last successful read {time(data.as_of)}</>}</p>}
        <section className="space-y-3">
          <h2 className="flex items-center gap-2 text-base font-semibold" role="status">
            <span className={"size-2 rounded-full " + (admission === "ready" ? "bg-emerald-600" : "bg-amber-500")} />
            {admissionLabels[admission]}
          </h2>
          {fallback?.checked && <p>Checked {time(fallback.checked)}</p>}
          {data && <dl className="grid grid-cols-3 divide-x divide-gray-200 rounded-lg bg-gray-50 py-3">
            {([["Active requests", data.dispatch.active], ["Waiting messages", data.dispatch.waiting],
              ["Paused sessions with backlog", data.dispatch.paused]] as const).map(([label, n]) =>
              <div key={label} className="px-3"><dt className="text-xs text-gray-600">{label}</dt>
                <dd className="mt-1 text-2xl tabular-nums">{n}</dd></div>)}
          </dl>}
          {!!data?.dispatch.unconfirmed && <p>Retirement unconfirmed · {data.dispatch.unconfirmed}</p>}
        </section>
        {data && <>
          <section className="space-y-2">
            <h2 className="font-semibold">Request outcomes · last {period}</h2>
            <Requests data={data} />
            {toggle("failures", "Failure categories")}
            {open.includes("failures") && (data.failures?.length ?
              <Table headings={["Backend", "Category", "Failures", "Most recent"]}>
                {data.failures.map(row => <tr key={backend(row.backend) + row.kind}>
                  <td>{backend(row.backend)}</td><td>{categories[row.kind]}</td><td>{row.n}</td><td>{time(row.last_seen)}</td>
                </tr>)}
              </Table> : <p>{data.failures ? "No failures observed." : loading ? "Loading…" : "Temporarily unavailable"}</p>)}
          </section>
          <section className="space-y-2">
            <h2 className="font-semibold">Resources</h2>
            <Gauges data={data} />
            {toggle("resources", "Process and storage details")}
            {open.includes("resources") && <Gauges data={data} more />}
          </section>
          <Collection data={data} />
          <section>
            {toggle("connectors", "Connector requests")}
            {open.includes("connectors") && (data.connectors?.length ?
              <Table headings={["Connector", "Requests", "Success rate", "Average", "Peak", "Last request", "Legacy failure samples"]}>
                {connectorRows(data.connectors).map(({ row, key }) => <tr key={key}>
                  <td>{row.installation ?? "Unknown"}</td><td>{row.n}</td><td>{pct(row.success_pct)}</td>
                  <td>{duration(row.avg_ms)}</td><td>{duration(row.max_ms)}</td><td>{time(row.last_seen)}</td><td>{row.legacy_failure_samples}</td>
                </tr>)}
              </Table> : <p>{data.connectors ? "No requests observed." : loading ? "Loading…" : "Temporarily unavailable"}</p>)}
          </section>
        </>}
      </div>
    </div>
  </div>;
}
