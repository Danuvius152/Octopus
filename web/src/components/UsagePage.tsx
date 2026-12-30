import { useEffect, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { IconChartBar, IconChevronRight, IconRefresh } from "@tabler/icons-react";
import type { components } from "../api/contracts";
import { accountFetch } from "../lib/accountFetch";
import { RequestDeadline } from "../lib/requestDeadline";
import { useSessionStore } from "../stores/sessionStore";
import { PageHeader } from "./PageHeader";
import { QuotaPanel } from "./QuotaPanel";

type Summary = components["schemas"]["UsageSummary"];
type Row = components["schemas"]["UsageRow"];
type Backend = components["schemas"]["BackendKind"];
const backends = { codex: "Codex", "claude-code": "Claude Code", "antigravity-cli": "AGY" };
const units = { response: "Responses", result: "Results", model_item: "Model items", prompt: "Prompts" };
const scopes: Record<string, string> = {
  root: "Root", child: "Native child", main_only: "Main loop only", model_increment: "Per-model increments",
};
const number = new Intl.NumberFormat("en-US", { maximumFractionDigits: 2 });
const amount = (value: number | null, suffix = "") => value == null ? "—" : number.format(value) + suffix;
function dollarValue(value: string | null) {
  if (typeof value !== "string" || !/^\d+(?:\.\d+)?$/.test(value)) return null;
  const numeric = Number(value);
  return Number.isFinite(numeric) ? numeric : null;
}
function dollars(value: string | null) {
  if (value === null || dollarValue(value) === null) return "—";
  // Round the API's decimal text once, including values above Number's safe integer range.
  const [whole, fraction = ""] = value.split(".");
  const micros = (BigInt(whole + fraction.slice(0, 9).padEnd(9, "0")) + 500n) / 1000n;
  const digits = String(micros % 1000000n).padStart(6, "0").replace(/0+$/, "").padEnd(2, "0");
  return "$" + number.format(micros / 1000000n) + "." + digits;
}
function date(at: number, timeZone: string, ambiguous = false) {
  return new Date(at * 1000).toLocaleString(undefined, {
    month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZone,
    timeZoneName: ambiguous ? "shortOffset" : undefined,
  });
}
const choice = "rounded-md px-2 py-1.5 text-xs font-medium hover:bg-gray-100 aria-pressed:bg-primary-50 aria-pressed:text-primary-700";
const timezone = () => Intl.DateTimeFormat().resolvedOptions().timeZone;

function useHistory(token: string, account: number, page: number, filters: Filters, deny: Opening["deny"]) {
  const [last, setLast] = useState<{ filters: Filters; summary: Summary } | null>(null);
  const [failure, setFailure] = useState("");
  const [loading, setLoading] = useState(true);
  const refresh = useRef<() => void>(() => {});
  useLayoutEffect(() => {
    const { backend, ...options } = filters;
    const params = new URLSearchParams(options);
    if (backend) params.set("backend", backend);
    let current: RequestDeadline | null = null;
    async function read() {
      current?.finish();
      const request = new RequestDeadline();
      current = request;
      const valid = () => {
        const s = useSessionStore.getState();
        return current === request && s.token === token && s.accountGeneration === account &&
          s.mainView === "usage" && s.usageGeneration === page;
      };
      setLoading(true);
      setFailure("");
      try {
        const res = await request.wait(accountFetch(location.origin + "/api/usage/summary?" + params, {
          headers: { Authorization: "Bearer " + token }, cache: "no-store", signal: request.signal,
        }));
        if (!valid()) return;
        if (res?.status === 401 || res?.status === 403) {
          deny(true);
          return;
        }
        if (!res?.ok) throw Error();
        const next = await request.wait<Summary>(res.json());
        if (!valid()) return;
        if (!next) throw Error();
        setLast({ filters, summary: next });
      } catch {
        if (valid()) setFailure("Usage temporarily unavailable.");
      } finally {
        if (valid()) {
          setLoading(false);
          current = null;
        }
        request.finish();
      }
    }
    refresh.current = read;
    void read();
    return () => {
      current?.finish();
      current = null;
    };
  }, [account, page, filters, token, deny]);
  // The page owns one window. Only the trend and details depend on the selected group and backend.
  return { overview: last?.summary, data: last?.filters === filters ? last.summary : null, failure, loading, refresh };
}

function Metric({ label, children }: { label: string; children: ReactNode }) {
  return <span className="flex min-w-0 flex-col gap-0.5 [overflow-wrap:anywhere]">
    <span className="text-xs font-normal text-gray-600">{label}</span>{children}
  </span>;
}

function Breakdown({ row, tz }: { row: Row; tz: string }) {
  const parts = [
    ["input", "Input", row.input_tokens], ["output", "Output", row.output_tokens],
    ["read", "Cache read", row.cache_read_tokens], ["write", "Cache write", row.cache_write_tokens],
    ["reasoning", "Reasoning", row.reasoning_tokens],
  ] as const;
  return <div className="space-y-3 border-t border-gray-200 bg-gray-50 p-4 text-xs">
    <div className="grid grid-cols-2 gap-3 @lg:grid-cols-4">
      {parts.map(([field, label, value]) => {
        const partial = value !== null && row.coverage.some(c => (c.parts[field] ?? 0) < c.observed);
        const counts = partial ? row.coverage.map(c =>
          (c.parts[field] ?? 0) + "/" + c.observed + " " + units[c.unit].toLowerCase()).join(", ") : "";
        return <Metric key={field} label={counts ? label + " · " + counts : label}>{amount(value)}</Metric>;
      })}
      <Metric label="Latest whole turn">{amount(row.turn_ms === null ? null : row.turn_ms / 1000, " s")}</Metric>
      <Metric label="Latest first output">{amount(row.first_output_ms, " ms")}</Metric>
    </div>
    {row.status === "partial" || parts.some(([, , value]) => value === null) ||
      row.turn_ms === null || row.first_output_ms === null ?
      <p>Missing samples were not reported or invalid. — means no valid reading.</p> : null}
    {row.scopes.length > 0 && <p>{row.scopes.map(s => scopes[s]).join(" · ")}</p>}
    {row.collection_issues.map(issue => <p key={issue}>{issue}</p>)}
    {row.total_tokens !== null && (row.input_tokens === null || row.output_tokens === null) &&
      <p>Native total available without a full token breakdown.</p>}
    {row.speeds.length > 1 && row.speeds.map(s => <p key={s.backend}>
      <strong>{backends[s.backend]}</strong> · Weighted {amount(s.weighted, " tok/s")} · Latest {amount(s.latest, " tok/s")}
      {s.latest_at !== null && " · " + date(s.latest_at, tz, s.latest_ambiguous)}
    </p>)}
    {row.coverage.length === 0 && (row.turn_ms !== null || row.first_output_ms !== null) &&
      <p>TPS requires per-response timing. Only turn timing was recorded.</p>}
    {row.coverage.map(c => <div key={c.unit} className="space-y-1">
      <p><strong>{units[c.unit]}</strong> · Total {c.totals}/{c.observed} · Cache {c.cached}/{c.observed}
        {c.timed != null && <> · Timing {c.timed}/{c.observed}</>} · Priced {c.priced}/{c.observed}</p>
      {c.totals < c.observed && <p>Missing total or input/output breakdown.</p>}
      {c.cached < c.observed && <p>Missing or invalid input and cache read pair.</p>}
      {c.timed == null ? <p>No response clock for this unit.</p> :
        c.timed < c.observed && <p>Some responses lack output counts or valid response times.</p>}
    </div>)}
    {row.cache_pct === null && row.coverage.some(c => c.cached) && <p>No positive input denominator.</p>}
    {row.standard_usd !== null && <p>
      The total includes {dollars(row.standard_usd)} estimated at standard rates because the response tier was missing.
    </p>}
    {row.unpriced_reasons.map(reason => <p key={reason}>{reason}</p>)}
  </div>;
}

function Reading({ row, tz }: { row: Row; tz: string }) {
  const speed = row.speeds.length === 1 ? row.speeds[0] : null;
  const split = row.speeds.length > 1;
  const hasGaps = row.collection_issues.length > 0;
  const gapOnly = hasGaps && row.coverage.length === 0 && row.turn_ms === null && row.first_output_ms === null;
  const partial = hasGaps || row.coverage.some(c => c.priced < c.observed);
  const label = row.label_status === "deleted" ? <em>Agent deleted</em> :
    row.label_status === "unknown" ? <em>{row.backend ? "Model unknown" : "Agent unknown"}</em> : row.label;
  const name = <span className="[overflow-wrap:anywhere]">{label ?? (row.backend && backends[row.backend])}
    {row.label && row.backend && <span className="block text-xs text-gray-600">{backends[row.backend]}</span>}
  </span>;
  if (gapOnly) return <div className="grid gap-3 rounded-xl border border-gray-200 p-4 @3xl:grid-cols-6">
    {name}<span className="text-gray-600 @3xl:col-span-5">{row.collection_issues.join(" ")}</span>
  </div>;
  return <details className="group rounded-xl border border-gray-200 tabular-nums">
    <summary className="grid cursor-pointer list-none grid-cols-2 items-start gap-3 p-4 font-medium @3xl:grid-cols-6 hover:bg-gray-50">
      <span className="col-span-2 flex items-center gap-1.5 [overflow-wrap:anywhere] @3xl:col-span-1">
        <IconChevronRight size={14} className="shrink-0 group-open:rotate-90" />
        {name}
      </span>
      {row.status === "missing" ? <span className="col-span-2 text-gray-600">No observations</span> : <>
        <Metric label="Weighted TPS">{split ? "By backend" : amount(speed?.weighted ?? null, " tok/s")}</Metric>
        <Metric label="Latest TPS">{split ? "By backend" : amount(speed?.latest ?? null, " tok/s")}
          {speed?.latest_at != null && <span className="text-xs font-normal text-gray-600">
            {date(speed.latest_at, tz, speed.latest_ambiguous)}
          </span>}
        </Metric>
        <Metric label="Cache read">{amount(row.cache_pct, "%")}</Metric>
        <Metric label={row.total_tokens !== null && (hasGaps || row.coverage.some(c => c.totals < c.observed))
          ? "Tokens · partial" : "Total tokens"}>{amount(row.total_tokens)}</Metric>
        <Metric label={partial && row.usd ? "API USD · partial" : "API USD"}>{dollars(row.usd)}
          {row.standard_usd !== null && <span className="text-xs font-normal text-gray-600">
            Includes standard-rate estimates for missing response tiers
          </span>}
        </Metric>
      </>}
    </summary>
    {row.status !== "missing" && <Breakdown row={row} tz={tz} />}
  </details>;
}

function Trend({ data, usd, setUsd }: { data: Summary; usd: boolean; setUsd: (usd: boolean) => void }) {
  const [selected, select] = useState<number>();
  const hourly = data.window === "today" || data.window === "24h";
  const partialPeriod = hourly ? "partial hour" : "partial day";
  const count = usd ? "priced" : "totals";
  const format: Intl.DateTimeFormatOptions = { timeZone: data.tz, month: "short", day: "numeric",
    ...(hourly && { hour: "2-digit", minute: "2-digit", hourCycle: "h23" }) };
  const local = new Intl.DateTimeFormat(undefined, format);
  const labels = data.buckets.map(b => local.format(b.start_utc * 1000));
  const points = data.buckets.map((b, i) => {
    // Only repeated local hours need an offset.
    const label = hourly && (labels[i] === labels[i - 1] || labels[i] === labels[i + 1])
      ? new Date(b.start_utc * 1000).toLocaleString(undefined, { ...format, timeZoneName: "shortOffset" }) : labels[i];
    const value = usd ? dollars(b.usd) : amount(b.total_tokens, " tokens");
    const estimate = usd && b.standard_usd !== null && "Standard price estimate included · " + dollars(b.standard_usd);
    const coverage = b.coverage.some(c => c[count] < c.observed)
      ? b.coverage.map(c => `${c[count]}/${c.observed} ${units[c.unit].toLowerCase()} ${usd ? "priced" : "with totals"}`).join(", ")
      : "";
    return { at: b.start_utc, label, partial: b.partial, value: usd ? dollarValue(b.usd) : b.total_tokens,
      text: [label, b.partial && partialPeriod, value, estimate, coverage].filter(Boolean).join(" · ") };
  });
  const max = Math.max(...points.map(p => p.value ?? 0));
  const active = points.find(p => p.at === selected) ?? points.at(-1);
  return <section aria-label="Trend" className="rounded-xl border border-gray-200 p-4">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h2 className="font-semibold">Trend</h2>
      <div>{["Tokens", "USD"].map((name, i) => <button key={name} className={choice}
        aria-pressed={usd === !!i} onClick={() => setUsd(!!i)}>{name}</button>)}</div>
    </div>
    <p className="my-2 text-xs tabular-nums">{active?.text ?? "No observations"}</p>
    <div className="flex h-32 items-end justify-around gap-0.5 border-b border-gray-300 bg-gray-50">
      {points.map(p => <button key={p.at} className="flex h-full min-w-0 flex-1 items-end justify-center hover:bg-gray-100"
        aria-label={p.text} aria-pressed={p === active} onMouseEnter={() => select(p.at)}
        onFocus={() => select(p.at)} onClick={() => select(p.at)}>
        {p.value !== null && <span className={"w-4/5 max-w-16 rounded-t-sm " +
          (p === active ? "bg-primary-700" : "bg-primary-500") + (p.partial ? " opacity-60" : "")}
          style={{ height: max ? (p.value / max) * 100 + "%" : 0, minHeight: p.value ? 3 : 1 }} />}
      </button>)}
    </div>
    <div className="mt-2 flex justify-between text-xs text-gray-600">
      <span>{points[0]?.label}</span>{points.length > 1 && <span>{points.at(-1)?.label}</span>}
    </div>
  </section>;
}

type Props = { onToggleSidebar?: () => void };

export function UsagePage(props: Props) {
  const token = useSessionStore(s => s.token);
  const account = useSessionStore(s => s.accountGeneration);
  const page = useSessionStore(s => s.usageGeneration);
  const active = useSessionStore(s => s.mainView === "usage");
  return token && active ? <div className="usage-page flex h-full min-h-0 flex-col">
    <PageHeader crumbs={["Usage"]} icon={<IconChartBar size={16} />} onToggleSidebar={props.onToggleSidebar} />
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="@container mx-auto max-w-6xl space-y-5 px-4 py-5 text-sm text-gray-900">
        <UsageContent key={account + "/" + page} account={account} page={page} token={token} />
      </div>
    </div>
  </div> : null;
}

type Opening = { token: string; account: number; page: number; deny: (value: boolean) => void };

function UsageContent(props: Omit<Opening, "deny">) {
  const [denied, deny] = useState(false);
  return denied ? <p role="alert">Sign in to view usage.</p> : <>
    <QuotaPanel {...props} deny={deny} />
    <History {...props} deny={deny} />
  </>;
}
type Filters = Pick<Summary, "window" | "group" | "tz"> & { backend: Backend | "" };

function History(opening: Opening) {
  const [filters, setFilters] = useState<Filters>(() => ({ window: "7d", group: "backend", backend: "", tz: timezone() }));
  function change(patch: Partial<Filters>) {
    const tz = timezone();
    setFilters(previous => {
      const next = { ...previous, ...patch, tz };
      return previous.window === next.window && previous.group === next.group &&
        previous.backend === next.backend && previous.tz === tz ? previous : next;
    });
  }
  useEffect(() => {
    const update = () => change({});
    window.addEventListener("focus", update);
    return () => window.removeEventListener("focus", update);
  }, []);
  return <Report key={filters.window + "/" + filters.tz} {...opening} filters={filters} change={change} />;
}

function Report({ token, account, page, filters, change, deny }: Opening & {
  filters: Filters; change: (patch: Partial<Filters>) => void;
}) {
  const { window: period, group, backend: focus } = filters;
  const [usd, setUsd] = useState(false);
  const { overview, data, loading, failure, refresh } = useHistory(token, account, page, filters, deny);
  return <>
    <div className="flex flex-wrap items-center justify-between gap-1">
      <div>{(["today", "24h", "7d", "30d"] as const).map(w =>
        <button key={w} className={choice} aria-pressed={w === period} onClick={() => change({ window: w })}>
          {w === "today" ? "Today" : w}
        </button>)}</div>
      <button className="flex items-center gap-1 rounded-md p-2 hover:bg-gray-100" aria-label="Refresh usage"
        onClick={() => timezone() === filters.tz ? refresh.current() : change({})}>
        <IconRefresh size={15} className={loading ? "animate-spin" : ""} /> Refresh
      </button>
    </div>
    {loading && <p role="status">Loading usage…</p>}
    {failure && <p role="alert">{failure} {overview && "Last successful read " + date(overview.end_utc, overview.tz)}</p>}
    {overview && <section aria-label="Overview" className="space-y-2">
      <h2 className="font-semibold">Overview</h2>
      <p className="text-xs text-gray-600">
        API USD uses API list prices and does not measure actual charges or subscription quotas.
      </p>
      {overview.truncated_by && <p className="text-xs text-gray-600">
        {overview.truncated_by === "enabled" ? "Collection started " : "History retained from "}{date(overview.start_utc, overview.tz)}
      </p>}
      {overview.collection_limited && <p>Collection may be incomplete.</p>}
      {overview.overview.map(row => <Reading key={row.backend} row={row} tz={overview.tz} />)}
    </section>}
    <div className="flex flex-wrap items-center justify-between gap-3">
      <select className="rounded-lg border border-gray-200 p-2" aria-label="Focus backend" value={focus}
        onChange={e => change({ backend: e.target.value as Backend | "" })}>
        <option value="">All backends</option>
        {Object.entries(backends).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
      </select>
      <div>{(["backend", "model", "agent"] as const).map(g =>
        <button key={g} className={choice + " capitalize"} aria-pressed={group === g}
          onClick={() => change({ group: g })}>{g}</button>)}</div>
    </div>
    {data && <>
      <Trend data={data} usd={usd} setUsd={setUsd} />
      <section key={data.end_utc} aria-label="Breakdown" className="space-y-2">
        <h2 className="font-semibold">By {group}</h2>
        {!data.groups.length && <p>No observations</p>}
        {data.groups.map((row, i) => <Reading key={i} row={row} tz={data.tz} />)}
      </section>
    </>}
  </>;
}
