import { useEffect, useState, type ReactNode } from "react";
import { IconArrowRight, IconClock, IconTrash } from "@tabler/icons-react";
import { useSessionStore, type Agent, type Schedule } from "../stores/sessionStore";
import { nextRunLabel, scheduleDestination, schedules as scheduleList, selectNextScheduleRun } from "../lib/scheduleList";
import { selectSession } from "../lib/selectSession";
import { PageHeader } from "./PageHeader";

function ScheduleKnowledgeControl({ schedule }: { schedule: Schedule }) {
  const [operation, setOperation] = useState<{ current: () => boolean } | null>(null);
  const saving = !!operation?.current();
  const [error, setError] = useState<string | null>(null);
  const missing = schedule.invalid_reason === "knowledge_contract_missing";
  const mode = missing ? "" : schedule.wiki_mode ?? "auto";

  const change = async (wikiMode: string) => {
    const current = scheduleList.currentGuard();
    setOperation({ current });
    setError(null);
    try {
      await scheduleList.setWikiMode(schedule.id, wikiMode);
    } catch (cause) {
      if (current()) setError(cause instanceof Error ? cause.message : "Could not update Wiki maintenance.");
    } finally {
      if (current()) setOperation(null);
    }
  };

  return <div className="mt-3 text-[12.5px] text-gray-700">
    <label>
      Wiki maintenance
      <select aria-label={`Wiki maintenance for ${schedule.name}`} value={mode}
        disabled={saving || Boolean(schedule.invalid_reason && !missing)}
        className="ml-2 rounded border border-gray-300 bg-gray-50 px-2 py-1 text-gray-900"
        onChange={(event) => void change(event.target.value)}>
        {missing && <option value="" disabled>Choose permission</option>}
        <option value="auto">Automatic</option>
        <option value="read">Read only</option>
        <option value="maintain">Selected targets in message</option>
      </select>
    </label>
    {missing && <p className="mt-1">Review the message and choose permission for future runs. The schedule stays paused.</p>}
    {error && <p role="alert" className="mt-1 text-destructive">{error}</p>}
  </div>;
}

function formatWhen(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  const today = new Date();
  const sameDay = d.toDateString() === today.toDateString();
  const time = d.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
  if (sameDay) return `Today ${time}`;
  const yesterday = new Date(today);
  yesterday.setDate(today.getDate() - 1);
  if (d.toDateString() === yesterday.toDateString()) return `Yesterday ${time}`;
  return `${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${time}`;
}

const outcomeLabels = {
  success: "Succeeded",
  failed: "Failed",
  interrupted: "Interrupted",
  withdrawn: "Withdrawn before starting",
  cancelled_before_start: "Cancelled before starting",
};

const withdrawalLabels = new Map([
  ["service_restart_before_start", "Withdrawn before starting after a service restart"],
  ["shutdown", "Withdrawn before starting during shutdown"],
  ["archived", "Withdrawn before starting when the session was archived"],
  ["deleted", "Withdrawn before starting during session deletion"],
  ["session_owner_ended", "Withdrawn before starting when session processing ended"],
  ["working_directory_changed", "Withdrawn before starting because the working directory changed"],
]);

function CancelFireButton({ cancel }: { cancel: () => Promise<void> }) {
  const [pending, setPending] = useState(false);
  const submit = async () => {
    setPending(true);
    try { await cancel(); }
    finally { setPending(false); }
  };
  return <button type="button" onClick={() => void submit()} disabled={pending}
    className="mt-1 rounded-md px-1.5 py-1 text-[11px] font-medium text-destructive hover:bg-gray-100 disabled:opacity-60">
    {pending ? "Cancelling…" : "Cancel fire"}
  </button>;
}

function ScheduleRun({ label, agentId, sessionId, sessionAvailable, unverifiedSession, children }: {
  label: string;
  agentId?: string | null;
  sessionId?: string | null;
  sessionAvailable?: boolean | null;
  unverifiedSession?: boolean;
  children: ReactNode;
}) {
  return (
    <section aria-label={label} className="flex flex-wrap items-start gap-x-2.5 border-b border-gray-200 py-2 last:border-0">
      <div className="grow space-y-0.5 text-[12.5px] text-gray-700">
        <div className="font-medium text-gray-900">{label}</div>
        {children}
      </div>
      {sessionId && (sessionAvailable === false ? (
        <span className="px-1.5 py-1 text-[11px] text-gray-600">
          {unverifiedSession ? "Unverified session unavailable" : "Session unavailable"}
        </span>
      ) : (
        <button type="button" aria-label={unverifiedSession ? "Open unverified session" : `Open ${label.toLowerCase()} session`}
          className="inline-flex cursor-pointer items-center gap-1 rounded-md px-1.5 py-1 text-[11px] text-primary transition-colors hover:bg-gray-100"
          onClick={() => void selectSession(sessionId, agentId)}>
          {unverifiedSession ? "Open unverified session" : "Open session"} <IconArrowRight size={13} />
        </button>
      ))}
    </section>
  );
}

/** The Schedules manage page — one card per schedule in the main area.
 *
 * Replaces the old overview dialog. Each card leads with the name and its
 * recurrence in mono (the cron string is the truth; the label is the reading
 * of it), then the two things you actually want when auditing a schedule: the
 * agent it runs as, and the prompt it will send. Creation still happens from
 * chat — `/schedule 30m …` — because that's where you know what you want run.
 */
export function SchedulesPage({
  onToggleSidebar,
}: {
  onToggleSidebar: () => void;
}) {
  const token = useSessionStore((s) => s.token);
  const accountGeneration = useSessionStore((s) => s.accountGeneration);
  const agents = useSessionStore((s) => s.agents);
  const schedules = useSessionStore((s) => s.schedules);
  const showChat = useSessionStore((s) => s.showChat);
  const read = useSessionStore((s) => s.scheduleRead);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (token) void scheduleList.refresh();
  }, [token, accountGeneration]);

  const change = async (operation: () => Promise<void>) => {
    const current = scheduleList.currentGuard(); setError(null);
    try { await operation(); }
    catch (cause) { if (current()) setError(cause instanceof Error ? cause.message : "Could not change schedule"); }
  };

  const toggle = async (sched: Schedule) => {
    await change(() => scheduleList.setEnabled(sched.id, !sched.enabled));
  };

  const remove = async (sched: Schedule) => {
    if (!window.confirm(`Delete the schedule "${sched.name}"?`)) return;
    await change(() => scheduleList.remove(sched.id));
  };

  const agentById = (id: string): Agent | undefined =>
    agents.find((a) => a.id === id);
  const soonest = selectNextScheduleRun(schedules);

  return (
    <div className="schedules-page flex min-h-0 flex-1 flex-col">
      <PageHeader
        crumbs={["Schedules"]}
        meta={
          <>
            {schedules.length} schedule{schedules.length === 1 ? "" : "s"}
            {soonest && ` · ${nextRunLabel(soonest)}`}
          </>
        }
        onToggleSidebar={onToggleSidebar}
      />

      <div className="page-body">
        {(error || read.error) && <div role="alert" className="mb-3 text-sm text-destructive">
          {error || `List not synchronized: ${read.error}`}
          {read.error && <button onClick={() => void scheduleList.refresh()} className="ml-2 underline">Refresh schedules</button>}
        </div>}
        {schedules.length === 0 && (!read.loaded || read.error) ? <p>Schedules have not finished loading.</p> : schedules.length === 0 ? (
          <div className="schedules-empty card px-6 py-12 text-center">
            <IconClock size={22} className="mx-auto mb-3 text-gray-600" />
            <p className="text-sm text-gray-900">No schedules yet.</p>
            <p className="mt-1.5 text-[13px] text-gray-700">
              Type{" "}
              <code className="font-mono text-primary">/schedule 30m …</code> in
              any chat to create one.
            </p>
            <button
              type="button"
              className="btn-schedules-to-chat mt-4 text-[13px] font-medium text-primary hover:underline"
              onClick={showChat}
            >
              Back to chat →
            </button>
          </div>
        ) : (
          <div className="schedules-list flex flex-col gap-3.5">
            {schedules.map((sched) => {
              const agent = sched.agent_id ? agentById(sched.agent_id) : undefined;
              const { active_fire_id: fireId, active_request_id: requestId } = sched;
              const cancelled = sched.last_run_outcome === "cancelled_before_start";
              const invalidTiming = sched.invalid_reason === "invalid_run_at" || sched.invalid_reason?.startsWith("invalid_recurrence");
              const completedLabel = cancelled ? "Cancelled" : "Completed";
              return (
                <div key={sched.id} className={`schedule-item card overflow-hidden ${sched.enabled ? "" : "disabled"}`}>
                  <div className="flex items-start gap-3.5 px-5 py-4">
                    <span className="tile tile-lg tile-blue mt-0.5">
                      <IconClock size={15} />
                    </span>
                    <div className="min-w-0 flex-1">
                      <div className="schedule-name truncate text-[15px] font-semibold text-gray-950">
                        {sched.name}
                      </div>
                      <div className="schedule-interval mt-1 flex flex-wrap items-center gap-2 font-mono text-[11.5px] text-gray-700">
                        {sched.cron && sched.recurrence_label !== `Cron ${sched.cron}` && <span>{sched.cron}</span>}
                        <span className="text-gray-800">
                          {sched.recurrence_label}
                        </span>
                        {sched.timezone && (
                          <span className="text-primary-300">{sched.timezone}</span>
                        )}
                      </div>
                    </div>
                    <div className="flex shrink-0 items-center gap-2.5">
                      <span
                        className={`pill ${
                          sched.enabled ? "pill-success" : "pill-neutral"
                        }`}
                      >
                        {sched.enabled && <span className="dot" />}
                        {sched.enabled ? "Active" : "Paused"}
                      </span>
                      <button
                        type="button"
                        role="switch"
                        aria-checked={sched.enabled}
                        aria-label={sched.enabled ? "Pause schedule" : "Resume schedule"}
                        disabled={Boolean(sched.invalid_reason)}
                        className={`btn-toggle ${
                          sched.enabled ? "on" : "off"
                        } relative h-6 w-11 shrink-0 rounded-full transition-colors ${
                          sched.enabled ? "bg-primary" : "bg-gray-400"
                        }`}
                        onClick={() => toggle(sched)}
                      >
                        <span
                          className={`absolute top-0.5 size-5 rounded-full bg-white shadow transition-all ${
                            sched.enabled ? "left-[22px]" : "left-0.5"
                          }`}
                        />
                      </button>
                      <button
                        type="button"
                        className="btn-delete inline-flex size-8 items-center justify-center rounded-lg text-gray-600 transition-colors hover:bg-danger-bg hover:text-destructive"
                        onClick={() => remove(sched)}
                        title="Delete schedule"
                        aria-label={`Delete ${sched.name}`}
                      >
                        <IconTrash size={15} />
                      </button>
                    </div>
                  </div>

                  <div className="grid gap-x-8 gap-y-4 border-t border-gray-300 px-5 py-4 md:grid-cols-2">
                    <div>
                      <div className="text-[12.5px] text-gray-700">Target Agent</div>
                      <div className="mt-1.5 flex items-center gap-2">
                        <span className="tile tile-plain">
                          {agent?.avatar || "🐙"}
                        </span>
                        <span className="truncate text-[13.5px] text-gray-900">
                          {agent?.name ?? "Unknown agent"}
                        </span>
                      </div>
                      <p className="mt-2 text-[12.5px] text-gray-700">{scheduleDestination(sched)}</p>
                      <div className="mt-4 text-[12.5px] text-gray-700">
                        First message
                      </div>
                      <div className="schedule-prompt mt-1.5 rounded-lg border border-gray-300 bg-gray-50 px-3.5 py-2.5 text-[13px] leading-relaxed text-gray-900">
                        {sched.prompt}
                      </div>
                      <ScheduleKnowledgeControl schedule={sched} />
                      {sched.invalid_reason && sched.invalid_reason !== "knowledge_contract_missing" && <p role="alert" className="mt-2 text-xs text-destructive">
                        {invalidTiming
                          ? "This schedule is paused because it has invalid timing. Correct the timing before resuming."
                          : "This schedule's target could not be verified. It is paused. Create a schedule with a matching agent and conversation."}
                      </p>}
                    </div>
                    <div>
                      <div className="text-[12.5px] text-gray-700">Recent runs</div>
                      <div className="mt-1.5 flex flex-col">
                        {fireId && (
                          <ScheduleRun label="Active fire" agentId={sched.agent_id} sessionId={sched.active_session_id}
                            sessionAvailable={sched.active_session_available}>
                            <p>Fired <time dateTime={sched.active_fired_at ?? undefined}>{formatWhen(sched.active_fired_at)}</time></p>
                            {sched.active_reconciliation_pending && <p>Awaiting confirmation</p>}
                            {requestId && <CancelFireButton key={requestId}
                              cancel={() => change(() => scheduleList.cancelActiveFire(sched.id, fireId, requestId))} />}
                          </ScheduleRun>
                        )}
                        {sched.last_unknown_fire_id && (
                          <ScheduleRun label="Unconfirmed fire" agentId={sched.agent_id} sessionId={sched.last_unknown_session_id}
                            sessionAvailable={sched.last_unknown_session_available}>
                            <p>Fired <time dateTime={sched.last_unknown_fired_at ?? undefined}>{formatWhen(sched.last_unknown_fired_at)}</time></p>
                            <p>Outcome unknown</p>
                          </ScheduleRun>
                        )}
                        {sched.last_run_outcome === "legacy/unknown" ? (
                          <ScheduleRun label="Legacy history" agentId={sched.agent_id} sessionId={sched.last_run_session_id}
                            sessionAvailable={sched.last_run_session_available} unverifiedSession>
                            {sched.last_fired_at && <p>Recorded trigger time <time dateTime={sched.last_fired_at}>{formatWhen(sched.last_fired_at)}</time></p>}
                            <p>Outcome unknown</p>
                          </ScheduleRun>
                        ) : sched.last_run_outcome ? (
                          <ScheduleRun
                            label="Last completed"
                            agentId={sched.agent_id} sessionId={sched.last_run_session_id}
                            sessionAvailable={sched.last_run_session_available}
                          >
                            {sched.last_fired_at && <p>Fired <time dateTime={sched.last_fired_at}>{formatWhen(sched.last_fired_at)}</time></p>}
                            {sched.last_completed_at && <p>{completedLabel} <time dateTime={sched.last_completed_at}>{formatWhen(sched.last_completed_at)}</time></p>}
                            {sched.last_completed_fire_id && !sched.last_completed_at &&
                              <p>{cancelled ? "Cancellation" : "Completion"} time unknown</p>}
                            <p>{(sched.last_run_outcome === "withdrawn" && sched.last_run_reason
                              ? withdrawalLabels.get(sched.last_run_reason) : undefined) ?? outcomeLabels[sched.last_run_outcome]}</p>
                          </ScheduleRun>
                        ) : !sched.active_fire_id && !sched.last_unknown_fire_id && (
                          <div className="py-2 text-[13px] text-gray-700">
                            Hasn't run yet
                          </div>
                        )}
                        {sched.next_run_at && (
                          <div className="flex items-center gap-2.5 py-2">
                            <span className="inline-block size-1.5 shrink-0 rounded-full bg-primary-200" />
                            <span className="text-[13px] text-gray-900">
                              <time dateTime={sched.next_run_at} title={sched.next_run_at}>
                                {formatWhen(sched.next_run_at)} local time
                              </time>
                            </span>
                            <span className="ml-auto font-mono text-[11px] text-gray-700">
                              next
                            </span>
                          </div>
                        )}
                      </div>
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}
