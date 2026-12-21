import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { handleWsMessage } from "../hooks/useWebSocket";
import { useSessionStore } from "../stores/sessionStore";
import { selectSession } from "./selectSession";
import { readDispatchState } from "./sessionDispatch";

const snapshot = (generation = "service-a", revision = 2, paused = true) => ({
  generation, revision, paused, active_request_id: null, active_operation: null,
  items: [{ request_id: "bg-1", operation: "message" as const, source: "bg", summary: "completed command", priority: false }],
});

beforeEach(() => useSessionStore.setState({
  token: "test-token", sessions: [], messages: {}, dispatchStates: {}, dispatchGeneration: null,
  retiredDispatchGenerations: [], dispatchUnavailable: {}, lastAppliedSeq: {},
  pendingQuestions: {},
}));
afterEach(() => vi.unstubAllGlobals());

it("requires an explicit operation for active and queued inputs", () => {
  const valid = { ...snapshot(), active_operation: null,
    items: [{ ...snapshot().items[0], operation: "message" }] };
  expect(readDispatchState(valid)).not.toBeNull();
  expect(readDispatchState({ ...valid, input_action: "queued", input_reason: "unknown" })).toBeNull();
  const { active_operation: _active, ...missingActive } = valid;
  expect(readDispatchState(missingActive)).toBeNull();
  const { operation: _operation, ...missingOperation } = valid.items[0];
  expect(readDispatchState({ ...valid, items: [missingOperation] })).toBeNull();
  expect(readDispatchState({ ...valid, active_request_id: "running", active_operation: null })).toBeNull();
});

it("validates explicit host permission and never restores it from a late detail", () => {
  const target = { kind: "claude_host", request_id: "original", attempt_id: "a", revision: 2 };
  const held = { ...snapshot(), stop_target: target };
  for (const patch of [{ attempt_id: null }, { revision: 3 }, { revision: false }, { kind: "request" }]) {
    expect(readDispatchState({ ...held, stop_target: { ...target, ...patch } })).toBeNull();
  }
  expect(readDispatchState({ ...held, stop_status: "stopping" })).toBeNull();
  const start = useSessionStore.getState();
  handleWsMessage({ type: "dispatch_state", session_id: "chat", dispatch_state: held });
  expect(useSessionStore.getState().dispatchStates.chat.stop_target).toEqual(target);
  handleWsMessage({ type: "dispatch_state", session_id: "chat", dispatch_state: snapshot("service-a", 3) });
  expect(start.applyExecutionSnapshot("chat", { dispatch_state: held, active_attempt: null }, start)).toBe(false);
  expect(useSessionStore.getState().dispatchStates.chat.stop_target).toBeUndefined();
});

it("keeps ordered attempt starts for backends without counters", () => {
  const attempt = { request_id: "r", attempt_id: "a" };
  const state = { ...snapshot(), active_request_id: "r", active_operation: "message",
    stop_target: { ...attempt, kind: "request", revision: 1 } };
  handleWsMessage({ type: "dispatch_state", session_id: "chat", dispatch_state: state });
  handleWsMessage({ type: "attempt_started", session_id: "chat", ...attempt,
    dispatch_order: { generation: "service-a", revision: 1 } });
  expect(useSessionStore.getState().activeAttempts.chat).toEqual(attempt);
});

it("loads dispatch pause on selection and keeps a newer live snapshot", async () => {
  vi.stubGlobal("fetch", vi.fn(async (url: string) => new Response(JSON.stringify(
    !new URL(url, window.location.origin).pathname.endsWith("/api/sessions/selected") ? [] : {
      id: "selected", messages: [], dispatch_state: snapshot(), active_attempt: null,
    }
  ))));
  await selectSession("selected");
  expect(useSessionStore.getState().dispatchStates.selected).toEqual(snapshot());
  handleWsMessage({ type: "dispatch_state", session_id: "selected", dispatch_state: snapshot("service-a", 4) });
  await selectSession("selected");
  expect(useSessionStore.getState().dispatchStates.selected.revision).toBe(4);
  expect(useSessionStore.getState().dispatchStates.selected.items[0].summary).toBe("completed command");
});

it("applies the same warning with a null work label from REST and WebSocket", async () => {
  const warned = { ...snapshot(), active_request_id: "request", active_operation: "message",
    idle_warning: { attempt_id: "attempt", after_seconds: 300, idle_seconds: 301,
      idle_limit_seconds: 1800, idle_policy_source: "profile", in_flight: null } };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => new Response(JSON.stringify(
    new URL(url, window.location.origin).pathname.endsWith("/api/sessions/selected") ? {
      id: "selected", messages: [], dispatch_state: warned,
      active_attempt: { request_id: "request", attempt_id: "attempt" },
    } : []
  ))));
  await selectSession("selected");
  expect(useSessionStore.getState().dispatchStates.selected).toEqual(warned);
  handleWsMessage({ type: "dispatch_state", session_id: "selected",
    dispatch_state: { ...warned, revision: 3 } });
  expect(useSessionStore.getState().dispatchStates.selected).toEqual({ ...warned, revision: 3 });
});

it("keeps a newer attempt and its activity across reversed HTTP reads and buffered starts", () => {
  const id = "retrying";
  const state = useSessionStore.getState();
  const detail = (attempt_id: string, revision: number) => ({
    active_attempt: { request_id: "request", attempt_id },
    dispatch_state: { ...snapshot("service-a", revision), active_request_id: "request", active_operation: "message",
      activity: { attempt_id, coverage: "root", unconfirmed_calls: revision, idle_limit_seconds: 1800,
        warning_seconds: 300, idle_policy_source: "backend", overall_limit_seconds: 0 } },
  });
  const a = detail("old", 3), b = detail("new", 4);
  expect(state.applyExecutionSnapshot(id, b, state)).toBe(true);
  expect(state.applyExecutionSnapshot(id, a, state)).toBe(false);
  handleWsMessage({ type: "attempt_started", session_id: id, ...a.active_attempt,
    dispatch_order: { generation: "service-a", revision: 3 } });
  handleWsMessage({ type: "dispatch_state", session_id: id, dispatch_state: a.dispatch_state });
  expect(useSessionStore.getState().activeAttempts[id]).toEqual(b.active_attempt);
  expect(useSessionStore.getState().dispatchStates[id]).toEqual(b.dispatch_state);
  state.setActiveAttempt(id, null);
  handleWsMessage({ type: "attempt_started", session_id: id, ...b.active_attempt,
    dispatch_order: { generation: "service-a", revision: 3 } });
  expect(useSessionStore.getState().activeAttempts[id]).toEqual(b.active_attempt);
});

it("accepts a restarted service and rejects a delayed retired service across sessions", () => {
  handleWsMessage({ type: "dispatch_state", session_id: "selected", dispatch_state: snapshot() });
  handleWsMessage({ type: "dispatch_state", session_id: "selected", dispatch_state: { ...snapshot("service-b", 0, false), items: [] } });
  handleWsMessage({ type: "dispatch_state", session_id: "other", dispatch_state: snapshot("service-a", 100) });
  expect(useSessionStore.getState().dispatchStates.selected.paused).toBe(false);
  expect(useSessionStore.getState().dispatchStates.other).toBeUndefined();
});

it("ignores an older-instance HTTP response that finishes after a fresh websocket", async () => {
  let finish!: (response: Response) => void;
  vi.stubGlobal("fetch", vi.fn((url: string) => new URL(url, window.location.origin).pathname.endsWith("/api/sessions/selected")
    ? new Promise<Response>((resolve) => { finish = resolve; }) : Promise.resolve(new Response("[]"))));
  const loading = selectSession("selected");
  handleWsMessage({ type: "dispatch_state", session_id: "selected", dispatch_state: { ...snapshot("service-b", 0, false), items: [] } });
  finish(new Response(JSON.stringify({ id: "selected", messages: [], dispatch_state: snapshot("service-a", 100), active_attempt: null,
    pending_questions: [{ question_id: "retired-question", questions: [{ question: "Old question" }] }],
  })));
  await loading;
  expect(useSessionStore.getState().dispatchGeneration).toBe("service-b");
  expect(useSessionStore.getState().dispatchStates.selected.paused).toBe(false);
  expect(useSessionStore.getState().pendingQuestions.selected ?? []).toEqual([]);
});
