import { useMemo, useSyncExternalStore } from "react";
import { confirmAuxiliaryTask, hasMountedBgCard, loadBgTaskSnapshot, loadSessionSnapshot, subscribeMountedBgCards } from "../lib/hydrateSession";
import { representedBgTaskIds } from "../lib/toolIdentity";
import { useSessionStore } from "../stores/sessionStore";

/** Auxiliary failures retain their cards without blocking the conversation. */
export function SessionAuxiliaryNotice({ sessionId }: { sessionId: string }) {
  const pending = useSessionStore((s) => s.rootTextPending[sessionId]);
  const error = useSessionStore((s) => s.sessionAuxiliaryErrors[sessionId]);
  const failedBgTasks = useSessionStore((s) => s.bgTaskReadFailures[sessionId]);
  const transcript = useSessionStore((s) => failedBgTasks ? s.messages[sessionId] : undefined);
  const represented = useMemo(() => representedBgTaskIds(transcript), [transcript]);
  const showsTask = (id: string) => represented.has(id) || hasMountedBgCard(sessionId, id);
  const hasUnrepresentedBgError = useSyncExternalStore(subscribeMountedBgCards,
    () => !!failedBgTasks && Array.from(failedBgTasks.keys()).some((id) => !showsTask(id)));
  if (!error && !hasUnrepresentedBgError && pending === undefined) return null;
  return <div className="shrink-0 px-4 py-1 text-xs text-muted-foreground">
    {pending !== undefined && <p role="alert">
      A reply was saved while history was loading.{" "}
      <button type="button" className="underline" onClick={() => void loadSessionSnapshot(sessionId).catch(() => {})}>
        Refresh history
      </button>
    </p>}
    {(error || hasUnrepresentedBgError) && <p role="alert">
      {error ?? "Could not refresh background task details."}{" "}
      <button type="button" className="underline" aria-label="Retry background task details"
        onClick={() => {
          const state = useSessionStore.getState();
          if (state.sessionAuxiliaryErrors[sessionId]) void loadBgTaskSnapshot(sessionId).catch(() => {});
          for (const taskId of state.bgTaskReadFailures[sessionId]?.keys() ?? []) {
            if (!showsTask(taskId)) confirmAuxiliaryTask(sessionId, taskId, "retry");
          }
        }}>Retry</button>
    </p>}
  </div>;
}
