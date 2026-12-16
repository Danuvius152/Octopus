import { useMemo, useSyncExternalStore } from "react";
import { confirmAuxiliaryTask, hasMountedBgCard, loadBgTaskSnapshot, subscribeMountedBgCards } from "../lib/hydrateSession";
import { representedBgTaskIds } from "../lib/toolIdentity";
import { useSessionStore } from "../stores/sessionStore";

/** Auxiliary failures retain their cards without blocking the conversation. */
export function SessionAuxiliaryNotice({ sessionId }: { sessionId: string }) {
  const error = useSessionStore((s) => s.sessionAuxiliaryErrors[sessionId]);
  const failedBgTasks = useSessionStore((s) => s.bgTaskReadFailures[sessionId]);
  const transcript = useSessionStore((s) => failedBgTasks ? s.messages[sessionId] : undefined);
  const represented = useMemo(() => representedBgTaskIds(transcript), [transcript]);
  const showsTask = (id: string) => represented.has(id) || hasMountedBgCard(sessionId, id);
  const hasUnrepresentedBgError = useSyncExternalStore(subscribeMountedBgCards,
    () => failedBgTasks?.some((id) => !showsTask(id)) ?? false);
  if (!error && !hasUnrepresentedBgError) return null;
  return <div className="shrink-0 px-4 py-1 text-xs text-muted-foreground">
    <p role="alert">
      {error ?? "Could not refresh background task details."}{" "}
      <button type="button" className="underline" aria-label="Retry background task details"
        onClick={() => {
          const state = useSessionStore.getState();
          if (state.sessionAuxiliaryErrors[sessionId]) void loadBgTaskSnapshot(sessionId).catch(() => {});
          for (const taskId of state.bgTaskReadFailures[sessionId] ?? []) {
            if (!showsTask(taskId)) confirmAuxiliaryTask(sessionId, taskId, "retry");
          }
        }}>Retry</button>
    </p>
  </div>;
}
