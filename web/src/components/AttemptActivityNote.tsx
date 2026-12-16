import type { AttemptActivity } from "../lib/sessionDispatch";

export function AttemptActivityNote({ activity }: { activity?: AttemptActivity }) {
  if (!activity) return null;
  const { unconfirmed_calls: calls, last_activity_at: last, last_activity_scope: scope,
    idle_limit_seconds: idle, overall_limit_seconds: overall, warning_seconds: warning } = activity;
  return <p className="text-xs text-muted-foreground">
    {activity.coverage === "root" ? `Root session only · ${calls} ${calls === 1 ? "call" : "calls"} with unknown child status`
      : "Root and child activity observed"}
    {last && scope && <> · Last {scope} activity <time dateTime={last}>{new Date(last).toLocaleString()}</time></>}
    {" · "}{idle ? `Idle limit ${idle}s` : "Idle checks off"} ({activity.idle_policy_source})
    {warning ? ` · Warning after ${warning}s` : " · Warnings off"}
    {overall ? ` · Overall limit ${overall}s` : " · No overall limit"}
  </p>;
}
