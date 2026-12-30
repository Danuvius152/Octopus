import { useCallback, useEffect, useRef } from "react";
import { newSubmissionId, type SubmissionReply } from "../lib/submission";
import type { ConversationHandoffSource } from "../lib/conversationHandoff";
import {
  loadSessionSnapshots,
  recoverRootText,
  observeSession,
  hydrateSession,
  confirmAuxiliaryTask,
} from "../lib/hydrateSession";
import { decodeWsEvent, type WsEvent } from "../lib/wsEvents";
import type { QuestionAnswerPayload } from "../lib/questionDrafts";
import { schedules } from "../lib/scheduleList";
import { sessions as sessionList } from "../lib/sessionList";
import { delegationWindowChanged } from "../lib/delegationReads";
import { refreshKnownAgents } from "../lib/refreshAgents";
import { modelCredentials } from "../lib/modelCredentials";
import { connectorInstallations } from "../lib/connectorInstallations";
import { applications, type ListEventSource } from "../lib/applicationList";
import { refreshWikiJobs } from "../lib/wikiJobs";
import type { WikiMessageMode } from "../lib/wikiComposer";
import { hasTranscriptBaseline, invalidateBrowserLogin, isHiddenPosition, onSessionForgotten, useSessionStore } from "../stores/sessionStore";
import { readAttemptIdentity, sameAttempt } from "../lib/toolIdentity";
import type { DispatchState } from "../lib/sessionDispatch";

const WS_PROTOCOL = window.location.protocol === "https:" ? "wss:" : "ws:";
const WS_URL = `${WS_PROTOCOL}//${window.location.host}/ws`;
// The route processes commands serially and the writer preserves receipt
// order. A queued pong alone cannot distinguish a busy socket from a dead one.
const RESUME_SILENCE_MS = 30_000;
const RESUME_PROBE_LIMIT_MS = 120_000;

// Access store actions directly (stable references, no re-renders)
const getState = () => useSessionStore.getState();

/** Snapshot-baseline dedup for WS message events.
 *
 * Events that correspond to a DB message row carry `seq`
 * (server-assigned). After loading a snapshot the store sets
 * `lastAppliedSeq[sessionId]` to `next_message_seq - 1`; any
 * subsequently-broadcast event with `seq <= baseline` is already in
 * the snapshot and must be dropped to avoid double-rendering.
 *
 * Events without `seq` (such as status) are ephemeral and always applied.
 *
 * Exported only so the unit tests can exercise the guard directly;
 * call sites (handleWsMessage) consume it internally.
 */
export function shouldApplyWsEvent(
  seq: number | null | undefined,
  baseline: number | undefined
): boolean {
  if (typeof seq !== "number") return true;
  const b = typeof baseline === "number" ? baseline : -1;
  return seq > b;
}

/** Exported for tests: the whole switch is a side-effecting reducer over the
 * store, and the token cases are ones a regression would silently sign
 * everyone out (or fail to). */
export function handleWsMessage(value: unknown, source?: ListEventSource) {
  const data = readWsEvent(value);
  if (data) applyWsEvent(data, source);
}

function readWsEvent(value: unknown): WsEvent | undefined {
  const decoded = decodeWsEvent(value);
  if (decoded.kind === "event") return decoded.event;
  if (decoded.kind === "invalid") console.warn("Ignored invalid WebSocket event", { type: decoded.type });
}

function applyWsEvent(data: WsEvent, source?: ListEventSource) {
  if (!sessionList.accepts(source)) return;
  const {
    addMessage: addMessageRaw,
    applyDispatchState,
    addPendingQuestion,
    lastAppliedSeq,
    appendStreamingText,
    clearStreamingText,
    upsertSubagent,
  } = getState();
  const sessionId = data.session_id ?? "";
  const type = data.type;
  const eventSessionId = type === "session_archived" ? data.old_session_id : sessionId;
  if (eventSessionId && type !== "session_created" && type !== "session_deleted" && sessionList.isDeletedInConnection(eventSessionId)) {
    return;
  }
  const applySocketDispatchState = (id: string, snapshot: DispatchState | undefined) => {
    applyDispatchState(id, snapshot);
    if (source && snapshot) applications.observeSocketGeneration(source, snapshot.generation);
  };
  if (type === "session_archived" || type === "session_unarchived") {
    // A successor can rebind schedules even if a later restore has already
    // superseded this session snapshot. Only the schedule list knows the result.
    if (data.type === "session_archived" && (data.new_session_id || data.archive_result?.new_session_id)) {
      schedules.changed(source);
    }
    const id = data.type === "session_archived" ? data.old_session_id : sessionId;
    const snapshot = data.dispatch_state;
    if (snapshot) {
      applySocketDispatchState(id, snapshot);
      const state = getState();
      if (state.dispatchGeneration !== snapshot.generation) return;
      const previous = state.sessionMembership[id];
      if (previous?.generation === snapshot.generation && previous.revision >= snapshot.revision) return;
      useSessionStore.setState({ sessionMembership: { ...state.sessionMembership,
        [id]: { generation: snapshot.generation, revision: snapshot.revision } } });
    }
  }
  const seq = data.seq ?? null;
  // The time the server stamped on the row this event is (`_tag_persisted`).
  // Injected once here rather than spelled out in each `addMessage` call below:
  // every event that represents a stored message carries it, and a shape that
  // forgot to copy it would silently lose the hover timestamp until a reload.
  const addMessage: typeof addMessageRaw = (sid, msg) =>
    addMessageRaw(sid, {
      ...msg,
      body_state: msg.body_state ?? data.body_state, detail_ref: msg.detail_ref ?? data.detail_ref,
      tool_preview_omitted: msg.tool_preview_omitted ?? data.tool_preview_omitted,
      tool_receipt_deferred: msg.tool_receipt_deferred ?? data.tool_receipt_deferred,
      identity_unavailable: msg.identity_unavailable ?? data.identity_unavailable,
      runtime_metadata: msg.runtime_metadata ?? data.runtime_metadata ?? readAttemptIdentity(data),
      seq: msg.seq ?? seq ?? undefined,
      created_at: msg.created_at ?? data.created_at ?? undefined,
    });
  if (seq !== null && sessionId) {
    const known = getState().messages[sessionId]?.find((message) => message.seq === seq);
    if ((!shouldApplyWsEvent(seq, lastAppliedSeq[sessionId]) || known) &&
        !(isHiddenPosition(known) && type !== "hidden_record") &&
        !(known?.identity_unavailable && data.type === "assistant_text" && data.root_text)) {
      return; // already in snapshot; ignore to avoid duplicate
    }
  }

  switch (data.type) {
    case "hidden_record": {
      const state = getState();
      // An archive successor reads its first window before selection.
      if (!hasTranscriptBaseline(state, sessionId) && (state.messageWindows[sessionId] ||
          state.activeSessionId !== sessionId && !sessionList.isOpeningTranscript(sessionId))) return;
      addMessageRaw(sessionId, { role: data.role, type: data.record_type, seq: data.seq, body_state: "inline",
        runtime_metadata: data.runtime_metadata });
      break;
    }
    case "browser_unavailable":
      addMessage(sessionId || "__global", { role: data.root_text ? "assistant" : "system", type: "notice",
        content: data.message, root_text: data.root_text,
        body_state: data.detail_ref ? "preview" : undefined, detail_ref: data.detail_ref });
      break;
    case "pong":
    case "reader_busy":
    case "submission":
    case "command_receipt":
      // Only the captured socket can settle a probe or a pending operation.
      break;
    case "attempt_started": {
      const state = getState();
      const order = data.dispatch_order;
      const current = state.dispatchStates[sessionId];
      if (order && (state.retiredDispatchGenerations.includes(order.generation) ||
          (current?.generation === order.generation && current.revision >= order.revision &&
            (current.active_request_id !== data.request_id ||
              (current.activity?.attempt_id ?? current.stop_target?.attempt_id) !== data.attempt_id)))) break;
      state.setActiveAttempt(sessionId, { request_id: data.request_id, attempt_id: data.attempt_id });
      break;
    }
    case "wiki_job_changed":
      getState().invalidateWikiJob(sessionId, { vault_id: data.vault_id, job_id: data.job_id, state_version: data.state_version });
      if (getState().mainView === "chat" && sessionId === getState().activeSessionId) {
        void refreshWikiJobs(sessionId).catch(() => {});
      }
      break;
    case "context_state":
      getState().applyContextState(sessionId, data.generation, data.context_state);
      break;

    case "dispatch_state":
      applySocketDispatchState(sessionId, data.dispatch_state);
      break;

    case "recording_failed":
      clearStreamingText(sessionId, readAttemptIdentity(data));
      applySocketDispatchState(sessionId, data.dispatch_state);
      addMessage(sessionId, { role: "system", type: "notice", content: data.message ?? "Result recording could not be confirmed. Inspect the recorded messages in this conversation." });
      break;

    case "queued":
    case "dequeued":
      applySocketDispatchState(sessionId, data.dispatch_state);
      break;

    case "delivery_notice":
      addMessage(sessionId, { role: "system", type: "notice", content: data.content ?? data.message });
      break;

    // Partial text, still being written. `addMessage` drops the buffer when
    // the completed block lands, so there's nothing to clear here.
    case "assistant_delta":
      if (data.root_text) {
        if (getState().mergeRootText(sessionId, { content: data.content, root_text: data.root_text }, false)) recoverRootText(sessionId);
      } else appendStreamingText(sessionId, data.content, data.runtime_metadata ?? readAttemptIdentity(data));
      break;

    // A schedule was created, changed or deleted — by this browser, another
    // tab, or an agent using its own schedule tool (schedule-tool.md §6).
    // The payload says only that the list moved; we refetch it.
    case "schedules_changed":
      schedules.changed(source);
      break;

    case "connector_installations_changed":
      void connectorInstallations.confirm();
      break;

    case "assistant_text":
      addMessage(sessionId, {
        root_text: data.root_text,
        role: data.tool_input?.acp_session_message ? "system" : "assistant",
        type: "text",
        content: data.content,
        tool_input: data.tool_input ?? undefined,
      });
      break;

    case "assistant_thinking":
      addMessage(sessionId, { role: "assistant", type: "thinking", content: data.content,
        tool_input: data.tool_input ?? undefined });
      break;

    case "assistant_thinking_delta":
      appendStreamingText(sessionId, data.content, data.runtime_metadata, data.tool_input.thinking_block_id);
      break;

    // Saved observations also supply the live card while the window advances.
    case "subagent":
      if (typeof data.card_id === "string") addMessage(sessionId, {
        role: "system", type: "native_subagent",
        acp_subagent_invocation: data.acp_subagent_invocation === true ? true : undefined,
        tool_input: Object.fromEntries(Object.entries(data).filter(([key]) =>
          !["type", "session_id", "seq", "created_at", "runtime_metadata", "summary", "prompt", "acp_subagent_invocation"].includes(key))),
      });
      upsertSubagent(sessionId, {
        task_id: data.task_id,
        ...(data.acp_subagent_invocation === true && seq !== null && { acp_subagent_invocation: true as const }),
        card_id: (data.card_id) ?? null,
        native_thread_id: (data.native_thread_id) ?? null,
        native_turn_id: (data.native_turn_id) ?? null,
        ...(data.runtime_metadata?.native && seq !== null && { status_seq: seq }),
        parent_thread_id: (data.parent_thread_id) ?? null,
        runtime_metadata: (data.runtime_metadata ?? undefined),
        tool_call_id: (data.tool_call_id) ?? null,
        tool_use_id: (data.tool_use_id) ?? null,
        status: (data.status) ?? "running",
        stop_reason: (data.stop_reason) ?? null,
        name: (data.name) ?? "",
        agent_path: data.agent_path,
        description: (data.description) ?? "",
        prompt: (data.prompt) ?? "",
        summary: (data.summary) ?? "",
        display_truncated: data.display_truncated ?? false,
        tokens: (data.tokens) ?? null,
        tool_uses: (data.tool_uses) ?? null,
        duration_ms: (data.duration_ms) ?? null,
        steps: data.steps ?? [],
      });
      break;

    case "tool_use": {
      const toolName = data.tool;
      const toolInput = data.input;
      addMessage(sessionId, {
        role: "assistant",
        type: "tool_use",
        tool_name: toolName,
        tool_input: toolInput ?? undefined,
        tool_use_id: data.tool_use_id ?? undefined,
      });
      break;
    }

    case "tool_result":
      addMessage(sessionId, {
        role: "tool",
        type: "tool_result",
        content: data.output,
        native_item_type: data.native_item_type,
        tool_name: data.tool ?? undefined,
        tool_input: data.tool_input ?? undefined,
        tool_use_id: data.tool_use_id ?? undefined,
        is_error: data.is_error,
      });
      break;

    case "tool_patch":
      addMessage(sessionId, { role: "tool", type: "tool_patch", content: data.content,
        tool_name: data.tool ?? undefined, tool_patch_omitted: data.tool_patch_omitted,
        tool_use_id: data.tool_use_id ?? undefined, tool_input: data.tool_input ?? undefined });
      break;

    case "native_compaction":
      addMessage(sessionId, { role: "system", type: "native_compaction", compaction: data.content });
      break;

    case "question_request": {
      const questionId = data.question_id;
      if (seq === null && getState().closedQuestionIds[sessionId]?.[questionId]) break;
      const questions = (data.questions) || [];
      addMessage(sessionId, {
        role: "assistant",
        type: "question_request",
        tool_name: "AskUserQuestion",
        tool_input: { questions, ...(data.form ? { form: data.form } : {}), deadline: data.deadline ?? null,
          request_id: data.request_id, attempt_id: data.attempt_id,
          interaction_policy: data.interaction_policy, wait_mode: data.wait_mode, snoozed: data.snoozed },
        tool_use_id: questionId,
      });
      addPendingQuestion(sessionId, {
        body_state: data.body_state, detail_ref: data.detail_ref, message_seq: data.message_seq,
        question_id: questionId,
        questions,
        ...(data.form ? { form: data.form } : {}),
        deadline: data.deadline,
        request_id: data.request_id,
        attempt_id: data.attempt_id,
        interaction_policy: data.interaction_policy, wait_mode: data.wait_mode, snoozed: data.snoozed,
      });
      break;
    }

    case "question_snoozed": {
      addMessage(sessionId, { role: "system", type: "question_snoozed", tool_use_id: data.question_id,
        tool_input: { request_id: data.request_id, attempt_id: data.attempt_id, deadline: data.deadline, snoozed: data.snoozed } });
      const original = getState().pendingQuestions[sessionId]?.find((question) => question.question_id === data.question_id &&
        question.request_id === data.request_id && question.attempt_id === data.attempt_id);
      if (original) addPendingQuestion(sessionId, { ...original, deadline: data.deadline, snoozed: data.snoozed });
      break;
    }

    case "question_answer": {
      const questionId = data.question_id;
      addMessage(sessionId, {
        role: "user",
        type: "question_answer",
        content: data.content,
        tool_use_id: questionId,
        tool_input: data.tool_input ?? undefined,
      });
      break;
    }

    case "question_closed": {
      const questionId = data.question_id;
      addMessage(sessionId, {
        role: "system",
        type: "question_closed",
        content: data.message,
        tool_use_id: questionId,
        tool_input: (data.tool_input) ?? { reason: data.reason },
      });
      break;
    }

    case "status":
      sessionList.status(sessionId, data);
      break;

    case "recovery":
      addMessage(sessionId, { role: "system", type: "recovery", content: data.content ?? data.message });
      break;

    case "result": {
      const identity = readAttemptIdentity(data);
      if (!addMessage(sessionId, {
        role: "system",
        type: "result",
        content: data.content ?? data.message,
        is_error: data.is_error,
        tool_input: identity ? { ...data.tool_input, attempt_context: identity } : data.tool_input ?? undefined,
        cost: data.cost ?? undefined,
        session_id: data.claude_session_id ?? undefined,
      })) {
        console.warn("Ignored result that contradicts the loaded transcript", { type: data.type });
        break;
      }
      if (sameAttempt(getState().activeAttempts[sessionId], identity) ||
          !identity && getState().activeAttempts[sessionId]?.request_id === data.request_id) getState().setActiveAttempt(sessionId, null);
      // A turn can end with no completed text block at all — an interrupt, a
      // failure, or a turn that only ran tools. Whatever was streaming is not
      // going to be superseded by a real message, so drop it here.
      if (!identity) clearStreamingText(sessionId);
      if (data.code === "auth_expired") {
        void modelCredentials.authenticationExpired();
      }
      if (getState().sessions.some((session) => session.id === sessionId && session.handoff_source)) {
        void observeSession(sessionId, "metadata", { fresh: true }).done.catch(() => {});
      }
      break;
    }

    // A message handed to the turn already running, rather than queued behind
    // it. Rendered immediately so you can see it landed mid-turn.
    case "steered":
      addMessage(sessionId, {
        role: "user",
        type: "text",
        content: data.content,
        steered: true,
        tool_input: data.tool_input ?? undefined,
        seq: seq ?? undefined,
      });
      break;

    case "user_message":
      addMessage(sessionId, {
        role: "user",
        type: "text",
        content: data.content,
        attachments: (data.attachments) ?? undefined,
        tool_input: data.tool_input ?? undefined,
        // Carry the row seq so "Fork from here" can target a just-sent
        // message without waiting for a detail reload (the event always
        // includes it for persisted rows).
        seq: seq ?? undefined,
      });
      break;

    case "error":
      clearStreamingText(sessionId, readAttemptIdentity(data));
      addMessage(sessionId || "__global", {
        role: "system",
        type: "error",
        content: data.message,
      });
      // A mid-turn 401 flagged the bound credential needs_reconnect server-side
      // (harness-credential-reauth.md §6). Refetch credentials so the Harness
      // sidebar lights up its "Re-authorize" badge without a manual reload.
      if (data.code === "auth_expired") {
        void modelCredentials.authenticationExpired();
      }
      break;

    case "application_created":
    case "application_updated":
    case "application_archived":
    case "application_deleted": {
      applications.receive(data, source);
      break;
    }

    // Agents (sidebar-pins.md §7) — the same global shape as applications:
    // the row comes down whole and the store mirrors it.
    case "agent_created":
    case "agent_updated": {
      const row = data.agent;
      if (row) getState().upsertAgent(row);
      break;
    }

    case "agent_archived": {
      const store = getState();
      if (data.agent) store.upsertAgent({ ...data.agent, archived: true });
      else if (!store.archiveAgentFromId(data.agent_id)) void refreshKnownAgents().catch(() => {});
      break;
    }
    case "agent_deleted": {
      const id = data.agent_id;
      if (id) getState().removeAgent(id);
      break;
    }

    case "bg_started":
    case "bg_completed":
    case "bg_delivery": {
      getState().applyBgTaskEvent(data);
      if (data.type === "bg_completed") confirmAuxiliaryTask(sessionId, data.task_id, "completion");
      if (data.type === "bg_delivery") confirmAuxiliaryTask(sessionId, data.task_id, "event");
      break;
    }

    case "delegation_started":
      delegationWindowChanged(sessionId, data, "started");
      break;

    case "delegation_delivery": {
      const incoming = data.delegation;
      if (!incoming?.delegation_id || !incoming.work_id || incoming.parent_session_id !== sessionId) break;
      getState().upsertDelegation(sessionId, incoming);
      delegationWindowChanged(sessionId, incoming, incoming.state === "running" ? "started" : "finished");
      break;
    }

    case "session_created":
      sessionList.announced(sessionId, data.session);
      break;

    case "session_unarchived": {
      const revived = data.session;
      if (revived?.id === sessionId) sessionList.restored(revived);
      break;
    }

    case "session_archived": {
      const successorId = data.new_session_id === undefined ? data.archive_result?.new_session_id : data.new_session_id;
      sessionList.archive(data.old_session_id, undefined, successorId, data.archive_result, data.name);
      break;
    }
    case "session_forked": {
      // A /fork duplicate was created (session-fork.md). The parent is
      // untouched, so we only ADD the new session to the list. The initiating
      // tab already added + switched to it via handleDuplicated; dedupe by id
      // so this broadcast is a no-op there and a plain add elsewhere. We don't
      // switch the active session — only the initiator follows the fork.
      const forkId = data.fork_session_id;
      const store = getState();
      if (store.sessions.some((s) => s.id === forkId)) break;
      // Fetch the authoritative SessionInfo rather than synthesizing a partial
      // one (Vera review) — gives the sidebar the right working_dir, backend,
      // fork flags, etc. Re-dedupe inside the callback in case the initiating
      // tab's own add raced in first.
      if (!store.token) break;
      void hydrateSession(forkId);
      break;
    }
    case "session_deleted":
      sessionList.remove(sessionId);
      break;
    default: {
      const unhandled: never = data;
      return unhandled;
    }
  }
}

export function useWebSocket() {
  const wsRef = useRef<WebSocket | null>(null);
  const token = useSessionStore((s) => s.token);
  const accountGeneration = useSessionStore((s) => s.accountGeneration);
  const dispatchGeneration = useSessionStore((s) => s.dispatchGeneration);
  useEffect(() => {
    if (token && dispatchGeneration !== null) void refreshKnownAgents().catch(() => {});
  }, [token, dispatchGeneration]);
  const submissions = useRef(new Map<string, {
    sessionId: string;
    finish: (reply: SubmissionReply) => void;
    retire: () => void;
  }>());
  const controls = useRef(new Map<string, {
    sessionId: string;
    operation: string;
    finish: (reply: SubmissionReply) => void;
    retire: () => void;
  }>());

  useEffect(() => onSessionForgotten((deletedId) => {
    for (const [reqId, pending] of [...submissions.current.entries()]) {
      if (pending.sessionId === deletedId) {
        submissions.current.delete(reqId);
        pending.retire();
      }
    }
    for (const [cmdId, pending] of [...controls.current.entries()]) {
      if (pending.sessionId === deletedId) {
        controls.current.delete(cmdId);
        pending.retire();
      }
    }
  }), []);

  useEffect(() => {
    if (!token) return;
    const pendingSubmissions = submissions.current;
    const pendingControls = controls.current;
    let reconnectTimer: ReturnType<typeof setTimeout> | undefined;
    let probeTimer: ReturnType<typeof setTimeout> | undefined;
    let probeId = 0;
    let lastInboundAt = 0;

    function currentAccount() {
      return getState().accountGeneration === accountGeneration && getState().token === token;
    }

    function cancelProbe() {
      clearTimeout(probeTimer);
      probeTimer = undefined;
    }

    function disconnect(ws: WebSocket) {
      cancelProbe();
      wsRef.current = null;
      const source = { socket: ws, accountGeneration };
      applications.disconnect(source);
      schedules.disconnect(source);
      sessionList.disconnect(source);
      for (const pending of pendingSubmissions.values()) {
        pending.finish({ accepted: false, state: "unknown", message: "Admission was not confirmed. Retry confirmation with the same submission identity." });
      }
      pendingSubmissions.clear();
      for (const pending of pendingControls.values()) {
        pending.finish({ accepted: false, state: "unknown", message: "Command delivery is unknown after disconnect. Refresh the conversation before trying again." });
      }
      pendingControls.clear();
      if (currentAccount()) getState().setConnected(false);
    }

    function retry() {
      if (reconnectTimer === undefined) return;
      clearTimeout(reconnectTimer);
      reconnectTimer = undefined;
      if (currentAccount()) connect();
    }

    function resume() {
      if (document.visibilityState !== "visible") return cancelProbe();
      if (!currentAccount() || probeTimer !== undefined) return;
      const ws = wsRef.current;
      if (!ws) return retry();
      const id = ++probeId;
      const replace = () => {
        if (wsRef.current !== ws || !currentAccount() || id !== probeId) return;
        if (document.visibilityState !== "visible") return cancelProbe();
        // The closing handshake can itself stall on a half-open connection.
        disconnect(ws);
        ws.close();
        connect();
      };
      // Inbound traffic rules out silence but cannot confirm the round trip.
      // Bound this observation so a later foreground event can try again.
      lastInboundAt = performance.now();
      const deadline = lastInboundAt + RESUME_PROBE_LIMIT_MS;
      const checkProbe = () => {
        const now = performance.now();
        const silenceDeadline = lastInboundAt + RESUME_SILENCE_MS;
        if (now >= silenceDeadline) return replace();
        if (now >= deadline) {
          cancelProbe();
          console.info("WebSocket round trip unconfirmed after foreground probe");
          return;
        }
        probeTimer = setTimeout(checkProbe, Math.min(silenceDeadline, deadline) - now);
      };
      probeTimer = setTimeout(checkProbe, RESUME_SILENCE_MS);
      // A pending handshake can confirm liveness with its own open event.
      if (ws.readyState === WebSocket.OPEN) {
        try {
          ws.send(JSON.stringify({ type: "ping", probe_id: id }));
        } catch {
          replace();
        }
      }
    }

    function connect() {
      if (wsRef.current?.readyState === WebSocket.OPEN ||
          wsRef.current?.readyState === WebSocket.CONNECTING) return;

      const ws = new WebSocket(`${WS_URL}?token=${encodeURIComponent(token)}`);
      wsRef.current = ws;

      ws.onopen = () => {
        if (wsRef.current !== ws || !currentAccount()) return;
        cancelProbe();
        getState().setConnected(true);
        applications.connect({ socket: ws, accountGeneration });
        schedules.connect({ socket: ws, accountGeneration });
        void connectorInstallations.confirm();
        sessionList.connect({ socket: ws, accountGeneration });

        // Re-fetch state after reconnect
        const snapshotStart = getState();
        const { activeSessionId, token: t } = snapshotStart;
        if (t) {
          void refreshKnownAgents().catch(() => {});

          if (activeSessionId) {
            void loadSessionSnapshots(activeSessionId).catch(() => {});
          }
        }
      };

      ws.onclose = (event) => {
        if (wsRef.current !== ws || !currentAccount()) return;
        disconnect(ws);
        // A revoked or disabled account must authenticate again; reconnecting
        // with the same rejected bearer cannot recover this connection.
        if (event.code === 4001) {
          void invalidateBrowserLogin();
          return;
        }
        reconnectTimer = setTimeout(retry, 3000);
      };

      ws.onerror = () => {
        ws.close();
      };

      ws.onmessage = (e) => {
        if (wsRef.current !== ws || !currentAccount()) return;
        try {
          const value: unknown = JSON.parse(e.data);
          const data = readWsEvent(value);
          if (!data) return;
          if (data.type === "pong") {
            if (data.probe_id === probeId) cancelProbe();
            return;
          }
          if (probeTimer !== undefined) lastInboundAt = performance.now();
          if (data.type === "reader_busy") return;
          if (data.type === "submission") {
            const pending = submissions.current.get(data.client_request_id);
            if (pending && pending.sessionId === data.session_id) {
              submissions.current.delete(data.client_request_id);
              pending.finish({ accepted: data.accepted, message: data.message ?? undefined,
                ...(data.state === "unknown" ? { state: "unknown" as const } : {}),
                ...(typeof data.code === "string" ? { code: data.code } : {}),
                ...(typeof data.request_id === "string" ? { requestId: data.request_id } : {}),
                ...(data.execution ? { execution: data.execution } : {}),
              });
            }
          } else if (data.type === "command_receipt") {
            const pending = controls.current.get(data.client_command_id);
            if (pending && pending.sessionId === data.session_id && pending.operation === data.operation) {
              controls.current.delete(data.client_command_id);
              pending.finish({ accepted: data.accepted, message: data.message ?? undefined, code: data.code ?? undefined });
            }
          } else {
            applyWsEvent(data, { socket: ws, accountGeneration });
          }
        } catch (error) {
          console.warn("Could not process WebSocket event", error);
        }
      };
    }

    connect();
    document.addEventListener("visibilitychange", resume);
    window.addEventListener("online", resume);

    return () => {
      document.removeEventListener("visibilitychange", resume);
      window.removeEventListener("online", resume);
      clearTimeout(reconnectTimer);
      const ws = wsRef.current;
      if (ws) {
        disconnect(ws);
        ws.close();
      }
    };
  }, [token, accountGeneration]);

  const send = useCallback((data: Record<string, unknown>) => {
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify(data));
      return true;
    }
    return false;
  }, []);

  const sendMessage = useCallback(
    (sessionId: string, content: string, attachmentIds?: string[], wikiMode?: WikiMessageMode, submissionId?: string,
      recoveryOfClientId?: string, expectedBackend?: string, handoffSource?: ConversationHandoffSource): Promise<SubmissionReply> => {
      // Don't optimistically add to chat — the backend broadcasts a
      // user_message event whether the prompt fires immediately or after
      // dequeue, so a single broadcast handler keeps state consistent.
      const payload: Record<string, unknown> = {
        type: "send_message",
        session_id: sessionId,
        content,
        expected_backend: expectedBackend,
      };
      if (attachmentIds && attachmentIds.length > 0) {
        payload.attachment_ids = attachmentIds;
      }
      if (wikiMode) payload.wiki_mode = wikiMode;
      if (recoveryOfClientId) payload.recovery_of_client_id = recoveryOfClientId;
      if (handoffSource) payload.handoff_source = handoffSource;
      let clientRequestId: string;
      try {
        clientRequestId = submissionId || newSubmissionId();
      } catch (error) {
        return Promise.resolve({ accepted: false, code: "secure_randomness_unavailable",
          message: error instanceof Error ? error.message : "Secure randomness is unavailable." });
      }
      payload.client_request_id = clientRequestId;
      if (wsRef.current?.readyState !== WebSocket.OPEN) {
        return Promise.resolve({ accepted: false, code: "not_sent", message: "Disconnected. Your message was not sent." });
      }
      return new Promise<SubmissionReply>((resolve) => {
        let settled = false;
        const timeout = setTimeout(() => {
          submissions.current.delete(clientRequestId);
          finish({ accepted: false, state: "unknown", clientRequestId, message: "Admission was not confirmed. Retry confirmation with the same submission identity." });
        }, 30_000);
        const finish = (reply: SubmissionReply) => {
          if (settled) return;
          settled = true;
          clearTimeout(timeout);
          resolve({ ...reply, clientRequestId });
        };
        const retire = () => {
          if (settled) return;
          settled = true;
          clearTimeout(timeout);
          resolve({ accepted: false, code: "session_deleted", clientRequestId, message: "The session was deleted." });
        };
        submissions.current.set(clientRequestId, { sessionId, finish, retire });
        try {
          if (!send(payload)) throw new Error("Disconnected");
        } catch {
          submissions.current.delete(clientRequestId);
          finish({ accepted: false, code: "not_sent", message: "Your message could not be sent." });
        }
      });
    },
    [send]
  );

  const sendCommand = useCallback((data: Record<string, unknown>): Promise<SubmissionReply> => {
    const sessionId = String(data.session_id);
    const operation = String(data.type);
    // The question form owns snooze feedback and its ordering against answers.
    const showNotice = operation !== "snooze_question";
    let id: string;
    try {
      id = typeof data.client_command_id === "string" ? data.client_command_id : newSubmissionId();
    } catch (error) {
      const message = error instanceof Error ? error.message : "Secure randomness is unavailable.";
      // A local failed notice has no wire identity and cannot be replayed.
      if (showNotice) getState().setControlCommand({ id: `unsent:${sessionId}:${operation}`, sessionId, operation, state: "failed", message });
      return Promise.resolve({ accepted: false, code: "secure_randomness_unavailable", message });
    }
    const generation = getState().accountGeneration;
    const update = (state: "pending" | "accepted" | "failed" | "unknown", message?: string) => {
      if (!showNotice || getState().accountGeneration !== generation) return;
      if (state === "accepted") {
        getState().dismissControlCommand(id);
      } else {
        getState().setControlCommand({ id, sessionId, operation, state, message });
      }
    };
    update("pending");
    return new Promise<SubmissionReply>((resolve) => {
      let settled = false;
      const timeout = setTimeout(() => {
        controls.current.delete(id);
        finish({ accepted: false, state: "unknown", message: "Command confirmation timed out. Refresh before trying again." });
      }, 15_000);
      const finish = (reply: SubmissionReply) => {
        if (settled) return;
        settled = true;
        clearTimeout(timeout);
        if (operation === "interrupt" && reply.code === "stale_command" && getState().accountGeneration === generation) {
          getState().dismissControlCommand(id);
          void observeSession(sessionId, "detail", { fresh: true }).done.catch(() => {});
          resolve(reply);
          return;
        }
        update(reply.state === "unknown" ? "unknown" : reply.accepted ? "accepted" : "failed", reply.message);
        resolve(reply);
      };
      const retire = () => {
        if (settled) return;
        settled = true;
        clearTimeout(timeout);
        resolve({ accepted: false, code: "session_deleted", message: "The session was deleted." });
      };
      controls.current.set(id, { sessionId, operation, finish, retire });
      try {
        if (!send({ ...data, client_command_id: id })) {
          controls.current.delete(id);
          finish({ accepted: false, code: "not_sent", message: "Disconnected. The command was not sent." });
        }
      } catch {
        controls.current.delete(id);
        finish({ accepted: false, code: "not_sent", message: "The command could not be sent." });
      }
    });
  }, [send]);

  const interrupt = useCallback(
    (sessionId: string, displayed: DispatchState, accountGeneration: number): Promise<SubmissionReply> => {
      const { stop_target, generation, revision } = displayed;
      if (!stop_target || accountGeneration !== getState().accountGeneration) {
        return Promise.resolve({ accepted: false, code: "stale_command" });
      }
      return sendCommand({ type: "interrupt", session_id: sessionId, generation, revision, stop_target,
        request_id: stop_target.request_id, attempt_id: stop_target.attempt_id });
    },
    [sendCommand]
  );

  const answerQuestion = useCallback(
    (
      sessionId: string,
      questionId: string,
      answers: QuestionAnswerPayload,
      target?: import("../lib/submission").QuestionCommandTarget
    ) => {
      if (target && (target.accountGeneration !== getState().accountGeneration || target.generation !== getState().dispatchGeneration)) {
        return Promise.resolve({ accepted: false, code: "stale_command", message: "The original question identity changed. Check its receipt before continuing." });
      }
      const question = getState().pendingQuestions[sessionId]?.find((q) => q.question_id === questionId);
      return sendCommand({
        type: "answer_question",
        session_id: sessionId,
        question_id: questionId,
        answers,
        request_id: target ? target.requestId : question?.request_id ?? null,
        attempt_id: target ? target.attemptId : question?.attempt_id ?? null,
        ...(target ? { client_command_id: target.clientCommandId, generation: target.generation } : {}),
      });
    },
    [sendCommand]
  );

  const snoozeQuestion = useCallback((sessionId: string, questionId: string,
    target: import("../lib/submission").QuestionCommandTarget) => {
    if (target.accountGeneration !== getState().accountGeneration || target.generation !== getState().dispatchGeneration) {
      return Promise.resolve({ accepted: false, message: "The original question identity changed." });
    }
    return sendCommand({ type: "snooze_question", session_id: sessionId, question_id: questionId,
      client_command_id: target.clientCommandId, generation: target.generation,
      request_id: target.requestId, attempt_id: target.attemptId });
  }, [sendCommand]);

  const cancelCompact = useCallback((sessionId: string, requestId: string, generation: string) =>
    sendCommand({ type: "cancel_compact", session_id: sessionId, request_id: requestId, generation }), [sendCommand]);

  return { send, sendMessage, interrupt, answerQuestion, snoozeQuestion, cancelCompact };
}
