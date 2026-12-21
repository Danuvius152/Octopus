import { IconRefresh } from "@tabler/icons-react";
import type { useTaskControl } from "../hooks/useTaskControl";

type Control = ReturnType<typeof useTaskControl>;

export function TaskControlFeedback({ control, summaryOwnsReadError }: { control: Control; summaryOwnsReadError?: boolean }) {
  const { cancellation, controlError } = control;
  const readError = summaryOwnsReadError ? undefined : control.readError;
  if (!cancellation && !controlError && !readError) return null;
  return <div className="text-xs text-muted-foreground [overflow-wrap:anywhere]">
    {cancellation === "requested" && <div role="status">Cancellation requested.</div>}
    {cancellation === "unknown" && <div role="alert">Cancellation result is unconfirmed.</div>}
    {controlError && <div role="alert">{controlError}</div>}
    {readError && <div role="alert">{readError}</div>}
  </div>;
}

export function TaskRefreshButton({ control, onRefresh, label = "Refresh status" }: {
  control: Control; onRefresh: () => void; label?: string;
}) {
  return <button type="button" aria-label={label} title={label} disabled={control.pending} onClick={onRefresh}
    className="inline-flex size-6 shrink-0 items-center justify-center rounded text-muted-foreground hover:text-foreground hover:bg-accent disabled:opacity-50">
    <IconRefresh size={14} aria-hidden="true" />
  </button>;
}
