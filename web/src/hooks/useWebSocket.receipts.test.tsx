import { Socket } from "../test-support/socket";
import { act, cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { CommandNotices } from "../components/CommandNotices";
import { QuestionPrompt } from "../components/QuestionPrompt";
import { useSessionStore, type PendingQuestion } from "../stores/sessionStore";
import { handleWsMessage, useWebSocket } from "./useWebSocket";
import { deferred } from "../test-support/deferred";
import { observeSession } from "../lib/hydrateSession";

const optionalQuestion: PendingQuestion = { question_id: "q", request_id: "r", attempt_id: "a",
  interaction_policy: "human", wait_mode: "optional", questions: [{ question: "Which date?" }] };

function QuestionControls({ question }: { question: PendingQuestion | null }) {
  const { answerQuestion, snoozeQuestion } = useWebSocket();
  return <><CommandNotices sessionId="s" />
    {question && <QuestionPrompt sessionId="s" question={question}
      onSubmit={(id, answers, target) => answerQuestion("s", id, answers, target)}
      onSnooze={(id, target) => snoozeQuestion("s", id, target)} />}
  </>;
}

beforeEach(() => {
  vi.useFakeTimers();
  Socket.reset(1);
  vi.stubGlobal("WebSocket", Socket);
  useSessionStore.setState(useSessionStore.getInitialState(), true);
  useSessionStore.getState().setToken("receipt-test");
  useSessionStore.setState({ controlCommands: {}, activeAttempts: { s: { request_id: "r", attempt_id: "a" } },
    dispatchGeneration: "g", dispatchStates: { s: { generation: "g", revision: 1,
      stop_target: { kind: "request", request_id: "r", attempt_id: "a", revision: 1 }, active_request_id: "r", active_operation: "message" as const, paused: false, items: [] } } });
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); });

it.each([3, 5])("confirms Stop during continuous activity when the second detail has revision %i", async (revision) => {
  useSessionStore.setState({ activeAttempts: {} });
  const { result } = renderHook(useWebSocket);
  const socket = Socket.instances[0];
  const base = useSessionStore.getState().dispatchStates.s;
  const attempt = { request_id: "r", attempt_id: "a" };
  const dispatch = (n: number) => ({ ...base, revision: n, activity: {
    attempt_id: "a", coverage: "root", unconfirmed_calls: 0, last_activity_scope: "root",
    idle_limit_seconds: 0, overall_limit_seconds: 0, warning_seconds: null, idle_policy_source: "global",
    last_activity_at: new Date(n * 1000).toISOString(),
  } });
  const first = deferred<Response>(), confirmation = deferred<Response>();
  const fetch = vi.fn().mockReturnValueOnce(first.promise).mockReturnValueOnce(confirmation.promise);
  vi.stubGlobal("fetch", fetch);
  const read = observeSession("s", "detail");
  const progress = (n: number) => handleWsMessage({
    type: "dispatch_state", session_id: "s", dispatch_state: dispatch(n),
  });
  const detail = (n: number) => Response.json({ id: "s", messages: [], dispatch_state: dispatch(n), active_attempt: attempt });
  await act(async () => {
    progress(2);
    first.resolve(detail(1));
    await read.done;
    expect(fetch).toHaveBeenCalledTimes(2);
    progress(4);
    confirmation.resolve(detail(revision));
  });
  expect(useSessionStore.getState().dispatchStates.s).toEqual(dispatch(Math.max(4, revision)));
  const pending = result.current.interrupt("s", useSessionStore.getState().dispatchStates.s, useSessionStore.getState().accountGeneration);
  const payload = JSON.parse(socket.send.mock.calls[0][0]);
  expect(payload).toMatchObject({ type: "interrupt", ...attempt });
  act(() => socket.onmessage?.({ data: JSON.stringify({ type: "command_receipt", operation: "interrupt", session_id: "s",
    client_command_id: payload.client_command_id, accepted: true }) }));
  expect((await pending).accepted).toBe(true);
});

it("sends the displayed host unchanged and only refreshes on stale Stop", async () => {
  const { result } = renderHook(useWebSocket);
  const socket = Socket.instances[0];
  const state = useSessionStore.getState();
  const next = state.dispatchStates.s;
  const held = { ...next, active_request_id: null, active_operation: null,
    stop_target: { kind: "claude_host" as const, revision: 1, request_id: "old", attempt_id: "old-a" } };
  const fetch = vi.fn(async () => Response.json({ id: "s", messages: [], dispatch_state: next,
    active_attempt: { request_id: "r", attempt_id: "a" } }));
  vi.stubGlobal("fetch", fetch);
  const pending = result.current.interrupt("s", held, state.accountGeneration);
  const payload = JSON.parse(socket.send.mock.calls[0][0]);
  expect(payload).toMatchObject({ type: "interrupt", request_id: "old", attempt_id: "old-a", stop_target: held.stop_target });
  await act(async () => {
    socket.onmessage?.({ data: JSON.stringify({ type: "command_receipt", operation: "interrupt", session_id: "s",
      client_command_id: payload.client_command_id, accepted: false, code: "stale_command" }) });
    expect((await pending).accepted).toBe(false);
  });
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(socket.send).toHaveBeenCalledTimes(1);
  expect(useSessionStore.getState().controlCommands).toEqual({});
});

it("reports disconnected controls and correlates Stop with its attempt", async () => {
  const { result } = renderHook(useWebSocket);
  const socket = Socket.instances[0];
  socket.readyState = 3;
  expect((await result.current.interrupt("s", useSessionStore.getState().dispatchStates.s, useSessionStore.getState().accountGeneration)).accepted).toBe(false);
  expect(Object.values(useSessionStore.getState().controlCommands)[0].state).toBe("failed");
  socket.readyState = 1;
  const pending = result.current.interrupt("s", useSessionStore.getState().dispatchStates.s, useSessionStore.getState().accountGeneration);
  const payload = JSON.parse(socket.send.mock.calls[0][0]);
  expect(payload).toMatchObject({ request_id: "r", attempt_id: "a", type: "interrupt" });
  expect(useSessionStore.getState().controlCommands[payload.client_command_id].state).toBe("pending");
  act(() => socket.onmessage?.({ data: JSON.stringify({ type: "command_receipt", operation: "interrupt", session_id: "s",
    client_command_id: payload.client_command_id, accepted: true }) }));
  expect((await pending).accepted).toBe(true);
  expect(useSessionStore.getState().controlCommands[payload.client_command_id]).toBeUndefined();
});

it.each([true, false])("keeps pending cancel bound to the captured request and consumes its %s receipt", async (accepted) => {
  const { result } = renderHook(useWebSocket);
  const socket = Socket.instances[0];
  const pending = result.current.cancelCompact("s", "pending-original", "original-service");
  const payload = JSON.parse(socket.send.mock.calls[0][0]);
  expect(payload).toMatchObject({ type: "cancel_compact", session_id: "s", request_id: "pending-original", generation: "original-service" });
  expect(payload).not.toHaveProperty("attempt_id");
  act(() => socket.onmessage?.({ data: JSON.stringify({ type: "command_receipt", operation: "cancel_compact", session_id: "s",
    client_command_id: payload.client_command_id, accepted, ...(accepted ? {} : {
      code: "already_started", message: "Compaction already started. Use Stop to interrupt it.",
    }) }) }));
  const reply = await pending;
  expect(reply.accepted).toBe(accepted);
  if (!accepted) {
    expect(reply.code).toBe("already_started");
    render(<CommandNotices sessionId="s" />);
    expect(screen.getByRole("alert")).toHaveTextContent("Compaction already started. Use Stop");
  }
  expect(socket.send).toHaveBeenCalledTimes(1);
});

it.each([
  ["g", "next-request", "a2"], ["g", "r", "a2"], ["g", "r", null], ["g", null, null], ["new-service", "r2", "a2"],
])("hydrates a coherent Stop target %s / %s / %s before sending the control", async (generation, requestId, attemptId) => {
  const dispatch = { generation, revision: 2, active_request_id: requestId,
    stop_target: requestId && { kind: "request", request_id: requestId, attempt_id: attemptId, revision: 2 },
    active_operation: requestId === null ? null : "message" as const, paused: false, items: [] };
  const active = attemptId === null ? null : { request_id: requestId, attempt_id: attemptId };
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ id: "s", messages: [], dispatch_state: dispatch, active_attempt: active })));
  const { result } = renderHook(useWebSocket);
  const targets: unknown[] = [];
  const unsubscribe = useSessionStore.subscribe((state) => {
    if (state.dispatchStates.s?.revision === 2) targets.push(state.activeAttempts.s ?? null);
  });
  try {
    await act(async () => { await observeSession("s", "detail").done; });
    expect(useSessionStore.getState().activeAttempts.s ?? null).toEqual(active);
    expect(targets.every((target) => JSON.stringify(target) === JSON.stringify(active))).toBe(true);
    if (!requestId) {
      expect(useSessionStore.getState().dispatchStates.s.stop_target).toBeNull();
      return;
    }
    const pending = result.current.interrupt("s", useSessionStore.getState().dispatchStates.s, useSessionStore.getState().accountGeneration);
    const socket = Socket.instances[0];
    const payload = JSON.parse(socket.send.mock.calls[0][0]);
    expect(payload).toMatchObject({ type: "interrupt", request_id: requestId, attempt_id: attemptId, generation, revision: 2 });
    act(() => socket.onmessage?.({ data: JSON.stringify({ type: "command_receipt", operation: "interrupt", session_id: "s",
      client_command_id: payload.client_command_id, accepted: true }) }));
    expect((await pending).accepted).toBe(true);
  } finally {
    unsubscribe();
  }
});

it.each(["timer", "online"])("marks an unconfirmed Stop unknown and never replays it on %s reconnect", async (trigger) => {
  const { result } = renderHook(useWebSocket);
  const socket = Socket.instances[0];
  const pending = result.current.interrupt("s", useSessionStore.getState().dispatchStates.s, useSessionStore.getState().accountGeneration);
  act(() => {
    socket.close();
    socket.onclose?.({ code: 1006 });
    if (trigger === "timer") vi.advanceTimersByTime(3000);
    else window.dispatchEvent(new Event("online"));
  });
  expect(Socket.instances).toHaveLength(2);
  expect((await pending).state).toBe("unknown");
  expect(Object.values(useSessionStore.getState().controlCommands)[0].state).toBe("unknown");
  expect(Socket.instances[1].send).not.toHaveBeenCalled();
});

it("retires the foreground retry before a second failure, revocation or unmount", () => {
  const hook = renderHook(useWebSocket);
  function disconnect(code = 1006) {
    const socket = Socket.instances.at(-1)!;
    socket.close();
    socket.onclose?.({ code });
  }
  act(() => {
    disconnect();
    vi.advanceTimersByTime(1000);
    document.dispatchEvent(new Event("visibilitychange"));
    window.dispatchEvent(new Event("online"));
  });
  expect(Socket.instances).toHaveLength(2);
  act(() => {
    disconnect();
    vi.advanceTimersByTime(2999);
  });
  expect(Socket.instances).toHaveLength(2);
  act(() => vi.advanceTimersByTime(1));
  expect(Socket.instances).toHaveLength(3);
  act(() => {
    disconnect(4001);
    window.dispatchEvent(new Event("online"));
    vi.advanceTimersByTime(3000);
  });
  expect(Socket.instances).toHaveLength(3);
  expect(useSessionStore.getState().token).toBeFalsy();
  act(() => useSessionStore.getState().setToken("new-account"));
  act(() => disconnect());
  hook.unmount();
  window.dispatchEvent(new Event("online"));
  vi.advanceTimersByTime(3000);
  expect(Socket.instances).toHaveLength(4);
});

it("clears a confirmed answer without leaving a dismissible notice", async () => {
  const { result } = renderHook(useWebSocket);
  const socket = Socket.instances[0];
  const pending = result.current.answerQuestion("s", "question", [{ selected: ["Yes"] }]);
  render(<CommandNotices sessionId="s" />);
  expect(screen.getByRole("status")).toHaveTextContent("awaiting confirmation");
  const payload = JSON.parse(socket.send.mock.calls[0][0]);
  expect(payload).toMatchObject({ type: "answer_question", question_id: "question", answers: [{ selected: ["Yes"] }] });
  expect(useSessionStore.getState().controlCommands[payload.client_command_id].state).toBe("pending");
  act(() => socket.onmessage?.({ data: JSON.stringify({ type: "command_receipt", operation: "answer_question", session_id: "s",
    client_command_id: payload.client_command_id, accepted: true }) }));
  expect((await pending).accepted).toBe(true);
  expect(useSessionStore.getState().controlCommands[payload.client_command_id]).toBeUndefined();
  expect(screen.queryByLabelText("Command confirmations")).toBeNull();
});

it("consumes the original snooze receipt without inventing a paused question projection", async () => {
  const { result } = renderHook(useWebSocket);
  const socket = Socket.instances[0];
  const pending = result.current.snoozeQuestion("s", "q", { clientCommandId: "pause-original",
    accountGeneration: useSessionStore.getState().accountGeneration, generation: "g", requestId: "r", attemptId: "a" });
  expect(useSessionStore.getState().controlCommands["pause-original"]).toBeUndefined();
  act(() => socket.onmessage?.({ data: JSON.stringify({ type: "command_receipt", operation: "snooze_question", session_id: "s",
    client_command_id: "pause-original", accepted: true }) }));
  expect(useSessionStore.getState().controlCommands["pause-original"]).toBeUndefined();
  expect((await pending).accepted).toBe(true);
  expect(useSessionStore.getState().pendingQuestions.s).toBeUndefined();
});

it.each(["not sent", "unknown"] as const)("only retries snooze on interaction after reconnect when the prior delivery was %s", async (delivery) => {
  useSessionStore.getState().setPendingQuestions("s", [optionalQuestion]);
  const view = render(<QuestionControls question={optionalQuestion} />);
  const socket = Socket.instances[0];
  if (delivery === "not sent") socket.readyState = Socket.CLOSED;
  await act(async () => fireEvent.change(screen.getByRole("textbox"), { target: { value: "Monday" } }));
  expect(socket.send).toHaveBeenCalledTimes(delivery === "not sent" ? 0 : 1);
  await act(async () => {
    socket.readyState = Socket.CLOSED;
    socket.onclose?.({ code: 1006 });
    vi.advanceTimersByTime(3000);
  });
  expect(screen.getByText(/Pausing automatic expiry was not confirmed/)).toBeVisible();

  view.rerender(<QuestionControls question={null} />);
  const restored = { ...optionalQuestion };
  act(() => useSessionStore.getState().setPendingQuestions("s", [restored]));
  view.rerender(<QuestionControls question={restored} />);
  const next = Socket.instances[1];
  expect(next.send).not.toHaveBeenCalled();
  expect(screen.getByRole("textbox")).toHaveValue("Monday");
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Tuesday" } });
  expect(next.send).toHaveBeenCalledTimes(delivery === "not sent" ? 1 : 0);
});

it.each(["an answer starts", "the attempt changes"] as const)("keeps a stale wire snooze receipt out of both displays after %s", async (event) => {
  useSessionStore.getState().setPendingQuestions("s", [optionalQuestion]);
  const view = render(<QuestionControls question={optionalQuestion} />);
  const socket = Socket.instances[0];
  fireEvent.change(screen.getByRole("textbox"), { target: { value: "Monday" } });
  const command = JSON.parse(socket.send.mock.calls[0][0]);
  expect(command).toMatchObject({ type: "snooze_question", attempt_id: "a" });
  if (event === "an answer starts") {
    fireEvent.click(screen.getByRole("button", { name: "Submit" }));
    expect(screen.getByRole("button", { name: "Confirming…" })).toBeDisabled();
  } else {
    const replacement = { ...optionalQuestion, attempt_id: "new-attempt" };
    act(() => useSessionStore.getState().addPendingQuestion("s", replacement));
    view.rerender(<QuestionControls question={replacement} />);
    expect(screen.getByRole("textbox")).toHaveValue("");
  }

  await act(async () => socket.onmessage?.({ data: JSON.stringify({ type: "command_receipt", operation: "snooze_question",
    session_id: "s", client_command_id: command.client_command_id, accepted: false, message: "The old pause was rejected." }) }));
  expect(screen.queryByRole("alert")).not.toBeInTheDocument();
});

it("sends the answer owner's captured identity and rejects it after an identity change", async () => {
  const { result } = renderHook(useWebSocket);
  const target = { clientCommandId: "draft-command", accountGeneration: useSessionStore.getState().accountGeneration,
    generation: "g", requestId: "original-request", attemptId: "original-attempt" };
  const pending = result.current.answerQuestion("s", "question", [{ text: "once" }], target);
  const socket = Socket.instances[0];
  expect(JSON.parse(socket.send.mock.calls[0][0])).toMatchObject({ client_command_id: "draft-command",
    request_id: "original-request", attempt_id: "original-attempt", generation: "g" });
  act(() => socket.onmessage?.({ data: JSON.stringify({ type: "command_receipt", operation: "answer_question", session_id: "s",
    client_command_id: target.clientCommandId, accepted: true }) }));
  expect((await pending).accepted).toBe(true);
  act(() => useSessionStore.getState().setToken("another-account"));
  expect((await result.current.answerQuestion("s", "question", [{ text: "stale" }], target)).accepted).toBe(false);
  expect(socket.send).toHaveBeenCalledTimes(1);
});

it.each(["failed", "unknown"])("keeps a %s answer notice for review", async (state) => {
  const { result } = renderHook(useWebSocket);
  const socket = Socket.instances[0];
  const pending = result.current.answerQuestion("s", "question", [{ selected: ["Yes"] }]);
  render(<CommandNotices sessionId="s" />);
  const payload = JSON.parse(socket.send.mock.calls[0][0]);
  if (state === "failed") act(() => socket.onmessage?.({ data: JSON.stringify({ type: "command_receipt", operation: "answer_question",
    session_id: "s", client_command_id: payload.client_command_id, accepted: false, message: "The question is closed." }) }));
  else act(() => vi.advanceTimersByTime(15_000));
  expect((await pending).accepted).toBe(false);
  expect(useSessionStore.getState().controlCommands[payload.client_command_id].state).toBe(state);
  expect(screen.getByRole("alert")).toHaveTextContent(state === "failed" ? "The question is closed." : "Command confirmation timed out.");
  expect(screen.getByRole("button", { name: "Dismiss" })).toBeVisible();
});

it("retains the exact submission identity when confirming after a lost ACK", async () => {
  const { result } = renderHook(useWebSocket);
  const socket = Socket.instances[0];
  const pending = result.current.sendMessage("s", "perform once", undefined, undefined, "stable-submission");
  act(() => { socket.readyState = 3; socket.onclose?.({ code: 1006 }); vi.advanceTimersByTime(3000); });
  expect(await pending).toMatchObject({ accepted: false, state: "unknown", clientRequestId: "stable-submission" });
  const retried = result.current.sendMessage("s", "perform once", undefined, undefined, "stable-submission");
  const next = Socket.instances[1];
  expect(JSON.parse(next.send.mock.calls[0][0])).toEqual(JSON.parse(socket.send.mock.calls[0][0]));
  act(() => next.onmessage?.({ data: JSON.stringify({ type: "submission", session_id: "s",
    client_request_id: "stable-submission", accepted: true, request_id: "already-admitted" }) }));
  expect(await retried).toMatchObject({ accepted: true, requestId: "already-admitted" });
});

it("keeps live card completions across delayed reconnect responses and accepts new jobs", async () => {
  const waiting = new Map<string, (response: Response) => void>();
  vi.stubGlobal("fetch", vi.fn((url: string) => new Promise<Response>((resolve) => waiting.set(new URL(url).pathname, resolve))));
  useSessionStore.setState({ activeSessionId: "s", subagents: {}, bgTasks: {} });
  renderHook(useWebSocket);
  const socket = Socket.instances[0];
  act(() => socket.onopen?.());
  const emit = (data: Record<string, unknown>) => socket.onmessage?.({ data: JSON.stringify({ session_id: "s", ...data }) });
  act(() => {
    emit({ type: "subagent", task_id: "child", tool_call_id: "call", status: "completed", summary: "fresh answer" });
    emit({ type: "bg_started", task_id: "bg", command: "build", started_at: "now" });
    emit({ type: "bg_completed", task_id: "bg", status: "completed", exit_code: 0, completed_at: "now" });
  });
  const finish = async (status: string, newJobs = false) => {
    await act(async () => {
      const task = { id: "bg", session_id: "s", started_at: "now", status, output_preview: "", has_output: false, preview_truncated: false };
      waiting.get("/api/sessions/s")!(Response.json({ messages: [], active_attempt: null,
        dispatch_state: { generation: "g", revision: 1, active_request_id: "r", active_operation: "message" as const, paused: false, items: [] }, subagents: [
        { task_id: "child", tool_call_id: "call", status, summary: "snapshot" },
      ] }));
      waiting.get("/api/sessions/s/bg-task-summaries")!(Response.json(newJobs
        ? [{ ...task, status: "completed" }, { ...task, id: "bg-next" }]
        : [task]));
    });
    expect(waiting.has("/api/sessions/s/research")).toBe(false);
  };
  await finish("running");
  expect(useSessionStore.getState().subagents.s.call.summary).toBe("fresh answer");
  expect(useSessionStore.getState().bgTasks.s[0].status).toBe("completed");
  act(() => socket.onopen?.());
  await finish("running", true);
  expect(useSessionStore.getState().subagents.s.call.status).toBe("completed");
  expect(useSessionStore.getState().bgTasks.s).toEqual([
    expect.objectContaining({ id: "bg", status: "completed" }), expect.objectContaining({ id: "bg-next", status: "running" }),
  ]);
});

it("keeps recovery provenance on a new identity and on lost-ACK confirmation", async () => {
  const { result } = renderHook(useWebSocket);
  const original = Socket.instances[0];
  const pending = result.current.sendMessage("s", "restored", undefined, undefined, "new-request", "withdrawn-request");
  expect(JSON.parse(original.send.mock.calls[0][0])).toMatchObject({ client_request_id: "new-request", recovery_of_client_id: "withdrawn-request" });
  act(() => { original.readyState = 3; original.onclose?.({ code: 1006 }); vi.advanceTimersByTime(3000); });
  expect((await pending).state).toBe("unknown");
  const next = Socket.instances[1];
  expect(next.send).not.toHaveBeenCalled();
  const confirmation = result.current.sendMessage("s", "restored", undefined, undefined, "new-request", "withdrawn-request");
  expect(JSON.parse(next.send.mock.calls[0][0])).toEqual(JSON.parse(original.send.mock.calls[0][0]));
  act(() => next.onmessage?.({ data: JSON.stringify({ type: "submission", session_id: "s", client_request_id: "new-request", accepted: true,
    request_id: "durable-new-request", execution: { state: "withdrawn", recoverable_input: true,
      delivery_state: "none", state_version: 1, execution_owner_request_id: "durable-new-request" } }) }));
  expect(await confirmation).toMatchObject({ accepted: true, execution: { state: "withdrawn" } });
});

it("retires pending commands and ignores late events for a deleted session while keeping other sessions live", async () => {
  const fetcher = vi.fn(async () => Response.json([]));
  vi.stubGlobal("fetch", fetcher);
  const dispatchB = { generation: "g", revision: 1, paused: false, items: [],
    active_request_id: "r-b", active_operation: "message" as const,
    stop_target: { kind: "request" as const, request_id: "r-b", attempt_id: "a-b", revision: 1 } };
  useSessionStore.setState({
    sessions: [
      { id: "s", agent_id: "ag", name: "Deleted", status: "running", backend: "codex", working_dir: "/tmp", created_at: "now", message_count: 0, transcript_integrity: "ok", configuration_version: 0, archived: false, origin: "user", can_steer: false, can_fork: false, fork_is_full_copy: false, can_observe_context: false, can_compact: false },
      { id: "b", agent_id: "ag", name: "Live", status: "running", backend: "codex", working_dir: "/tmp", created_at: "now", message_count: 0, transcript_integrity: "ok", configuration_version: 0, archived: false, origin: "user", can_steer: false, can_fork: false, fork_is_full_copy: false, can_observe_context: false, can_compact: false },
    ],
    dispatchStates: { s: useSessionStore.getState().dispatchStates.s, b: dispatchB },
    activeAttempts: { s: { request_id: "r", attempt_id: "a" }, b: { request_id: "r-b", attempt_id: "a-b" } },
  });
  const { result } = renderHook(useWebSocket);
  const socket = Socket.instances[0];
  act(() => { socket.readyState = 1; socket.onopen?.(); });
  const pendingS = result.current.interrupt("s", useSessionStore.getState().dispatchStates.s, useSessionStore.getState().accountGeneration);
  const cmdS = JSON.parse(socket.send.mock.calls[0][0]);
  const pendingB = result.current.interrupt("b", useSessionStore.getState().dispatchStates.b, useSessionStore.getState().accountGeneration);
  const cmdB = JSON.parse(socket.send.mock.calls[1][0]);

  act(() => {
    socket.onmessage?.({ data: JSON.stringify({ type: "session_deleted", session_id: "s" }) });
  });
  expect(await pendingS).toMatchObject({ accepted: false, code: "session_deleted" });
  expect(useSessionStore.getState().controlCommands[cmdS.client_command_id]).toBeUndefined();
  expect(useSessionStore.getState().controlCommands[cmdB.client_command_id]?.state).toBe("pending");

  const fetchCallsBefore = fetcher.mock.calls.length;
  act(() => {
    // Late receipt (including stale_command) and late WS frames for deleted session s
    socket.onmessage?.({ data: JSON.stringify({ type: "command_receipt", session_id: "s", operation: "interrupt",
      client_command_id: cmdS.client_command_id, accepted: false, code: "stale_command" }) });
    socket.onmessage?.({ data: JSON.stringify({ type: "attempt_started", session_id: "s", request_id: "late", attempt_id: "late-att" }) });
    socket.onmessage?.({ data: JSON.stringify({ type: "dispatch_state", session_id: "s", dispatch_state: { generation: "g", revision: 9, paused: false, items: [], active_request_id: "late", active_operation: "message" } }) });
    socket.onmessage?.({ data: JSON.stringify({ type: "context_state", session_id: "s", generation: "g", context_state: null }) });
    socket.onmessage?.({ data: JSON.stringify({ type: "assistant_delta", session_id: "s", content: "ghost" }) });
    socket.onmessage?.({ data: JSON.stringify({ type: "wiki_job_changed", session_id: "s", vault_id: "vault-1", job_id: "job-1", state_version: 9 }) });
    socket.onmessage?.({ data: JSON.stringify({ type: "session_archived", old_session_id: "s", new_session_id: null,
      dispatch_state: { generation: "g", revision: 10, paused: false, items: [], active_request_id: null, active_operation: null } }) });
    socket.onmessage?.({ data: JSON.stringify({ type: "command_receipt", session_id: "b", operation: "interrupt",
      client_command_id: cmdB.client_command_id, accepted: true }) });
    vi.advanceTimersByTime(20_000);
  });
  expect(fetcher.mock.calls.length).toBe(fetchCallsBefore);
  const state = useSessionStore.getState();
  expect(state.controlCommands[cmdS.client_command_id]).toBeUndefined();
  expect(state.activeAttempts.s).toBeUndefined();
  expect(state.executionObservations.s).toBeUndefined();
  expect(state.dispatchStates.s).toBeUndefined();
  expect(state.contextStates.s).toBeUndefined();
  expect(state.sessionMembership.s).toBeUndefined();
  expect(state.streamingText.s).toBeUndefined();
  expect(state.wikiJobDirty.s).toBeUndefined();

  // Session B remains unaffected and settles normally.
  expect((await pendingB).accepted).toBe(true);
  expect(useSessionStore.getState().activeAttempts.b).toEqual({ request_id: "r-b", attempt_id: "a-b" });
});
