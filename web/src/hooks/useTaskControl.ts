import { useEffectEvent, useLayoutEffect, useMemo, useRef, useState } from "react";
import { accountFetch } from "../lib/accountFetch";
import { isSelectedChat, sessions, type SessionObservation } from "../lib/sessionList";
import { TaskHttpError, taskHttpError } from "../lib/taskHttpError";
import { useSessionStore } from "../stores/sessionStore";

type State = ReturnType<typeof useSessionStore.getState>;
type Cancellation = { taskId: string } | { body: object; onSettled: () => void };
interface Read { done: Promise<unknown>; cancel: () => void }
interface Feedback {
  pending?: boolean;
  cancellation?: "requested" | "unknown";
  controlError?: string;
  readError?: string;
}
interface Operation {
  finish: () => void;
  terminal: boolean;
  read?: Read;
}

/** A successful observation settles only the read. The store settles cancellation. */
export function useTaskControl(sessionId: string, identity: string, isTerminal: (state: State) => boolean) {
  const scope = useMemo(() => ({ sessionId, identity }), [sessionId, identity]);
  const [feedback, setFeedback] = useState<Feedback & { scope: typeof scope }>();
  const operation = useRef<Operation | null>(null);
  const source = useRef<SessionObservation | null>(null);
  const visible = feedback?.scope === scope ? feedback : undefined;

  const observe = useEffectEvent((state: State, previous: State) => {
    const active = operation.current;
    if (!source.current) return;
    // React may batch leaving and returning to the same chat into one render.
    if (state.activeSessionId !== previous.activeSessionId || state.mainView !== previous.mainView ||
        state.connected !== previous.connected || !sessions.current(source.current)) {
      active?.finish();
      source.current = null;
      setFeedback(undefined);
      return;
    }
    if (state.bgTasks === previous.bgTasks && state.delegations === previous.delegations) return;
    if (!isTerminal(state) || isTerminal(previous)) return;
    // An older read cannot publish a failure after completion. A late POST
    // can still supply a real control error, but cannot reopen cancellation.
    if (active) {
      active.terminal = true;
      if (active.read) active.finish();
    }
    setFeedback((last) => ({ scope, pending: !!active && !active.read, controlError: last?.controlError }));
  });

  useLayoutEffect(() => {
    const unsubscribe = useSessionStore.subscribe((state, previous) => observe(state, previous));
    return () => { unsubscribe(); operation.current?.finish(); source.current = null; };
  }, [scope]);

  function begin() {
    const start = useSessionStore.getState();
    if (operation.current || !isSelectedChat(start.activeSessionId, start) ||
        (start.activeSessionId && start.activeSessionId !== sessionId)) return;
    const lifetime = sessions.observe(sessionId, start);
    source.current = lifetime.observation;
    const original: Operation = {
      terminal: isTerminal(start),
      finish() {
        if (operation.current !== original) return;
        operation.current = null;
        original.read?.cancel();
        lifetime.finish();
      },
    };
    operation.current = original;
    return { start, original, current: () => operation.current === original && sessions.current(lifetime.observation) };
  }

  const cancel = async (url: string, target: Cancellation) => {
    const action = begin();
    if (!action) return;
    const { start, original, current } = action;
    setFeedback({ scope, pending: true });
    let result: Feedback;
    try {
      const body = "body" in target ? target.body : undefined;
      const response = await accountFetch(url, {
        method: "POST", headers: { Authorization: `Bearer ${start.token}`, ...(body ? { "Content-Type": "application/json" } : {}) },
        ...(body ? { body: JSON.stringify(body) } : {}), signal: AbortSignal.timeout(30_000),
      });
      if (!response.ok) {
        const label = response.status === 409 ? "Cancellation conflicts with the current task state"
          : response.status === 503 ? "Cancellation is temporarily unavailable" : "Cancellation failed";
        result = { controlError: (await taskHttpError(response, label)).message };
      } else if ("taskId" in target) {
        const receipt = await response.json();
        if (receipt?.task_id !== target.taskId || typeof receipt.cancelled !== "boolean") {
          result = { cancellation: "unknown" };
        } else {
          result = receipt.cancelled ? { cancellation: "requested" } : { controlError: "No cancellation signal was sent." };
        }
      } else result = { cancellation: "requested" };
    } catch {
      result = { cancellation: "unknown" };
    }
    if (current()) {
      if ("onSettled" in target) target.onSettled();
      setFeedback({ scope, ...result, cancellation: original.terminal ? undefined : result.cancellation });
    }
    original.finish();
  };

  const refresh = async (read: () => Read, onSuccess?: () => void) => {
    const action = begin();
    if (!action) return;
    const { original, current } = action;
    setFeedback({ ...visible, scope, pending: true });
    let readError: string | undefined;
    try {
      original.read = read();
      if (await original.read.done === null) readError = "Could not confirm current status.";
    } catch (error) {
      readError = error instanceof TaskHttpError ? error.message : "Could not confirm current status.";
    }
    if (current()) {
      if (!readError) onSuccess?.();
      setFeedback({ ...visible, scope, pending: false, readError });
    }
    original.finish();
  };

  return { ...visible, cancel, refresh };
}
