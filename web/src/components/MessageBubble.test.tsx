/**
 * Streaming text renders as plain text, not markdown.
 *
 * Re-parsing a growing string through remark-gfm + remark-math on every 50ms
 * flush is O(n²) work on a long answer and janks the main thread; half-written
 * markdown also renders broken while it arrives (an unclosed code fence, a lone
 * table row). The completed block that replaces it renders normally.
 */

import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { useLayoutEffect, useRef } from "react";

import fileChange from "../../../tests/fixtures/codex-file-change-result.json";
import { MessageBubble } from "./MessageBubble";
import { useSessionStore, type Message } from "../stores/sessionStore";
import agyOutcomes from "../lib/agyAnswerOutcomeReplay.json";
import { applyTranscript } from "../lib/transcript";
import { handleWsMessage } from "../hooks/useWebSocket";
import { nativeChatMessages } from "../lib/nativeOutput";
import { deferred } from "../test-support/deferred";

afterEach(cleanup);

it("identifies the original answer group for a native steer", () => {
  const view = render(<MessageBubble sessionId="agy" message={{
    role: "user", type: "text", content: "A correction",
    tool_input: { native_steer: true, native_steer_group: {
      request_id: "opening", attempt_id: "attempt", input_group_id: "opening-rpc",
    } },
  }} />);
  const marker = view.getByText("sent to this turn · processing unconfirmed").closest(".msg-steered-marker");
  expect(marker).toHaveAttribute("data-opening-request-id", "opening");
  expect(marker).toHaveAttribute("data-input-group-id", "opening-rpc");
});

it.each([
  ["bg", "bg:task-id", "[bg-task-result]\nBackground result"],
  ["delegation", "agent-terminal:work-id", "[agent-reply:Vera delegation=child-id]\nReview result"],
] as const)("reads the original %s receipt while the parent settles and after reload", async (source, deliveryId, content) => {
  const sessionId = "managed-return-session";
  const clientId = source + ":" + deliveryId;
  const requestId = "input-request-id";
  let state = "running";
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async () => Response.json({
    session_id: sessionId, client_request_id: clientId, request_id: requestId, operation: "message", accepted: true,
    execution: { state, delivery_state: "confirmed", execution_owner_request_id: "parent-id" },
  }));
  const message = { role: "user" as const, type: "text", content, seq: 4,
    tool_input: { request_context: { source, request_id: requestId, delivery_id: deliveryId, return_client_id: clientId } } };
  const card = <MessageBubble sessionId={sessionId} message={message} />;
  try {
    const view = render(card);
    expect(await view.findByText("Native input accepted · awaiting parent turn")).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledWith(expect.stringContaining(`/submission?client_id=${encodeURIComponent(clientId)}`), expect.anything());

    state = "done";
    act(() => useSessionStore.setState({ dispatchStates: { [sessionId]: {
      generation: "runtime", revision: 1, paused: false, active_request_id: null, active_operation: null, items: [],
    } } }));
    expect(await view.findByText("Native input accepted · parent turn settled")).toBeInTheDocument();
    view.unmount();

    const restored = render(card);
    expect(await restored.findByText("Native input accepted · parent turn settled")).toBeInTheDocument();
  } finally {
    fetch.mockRestore();
  }
});

it("shows a recovered standalone return with unknown execution after reload", async () => {
  const sessionId = "recovered-session";
  const requestId = "original-background-result";
  const clientId = "bg:bg:task";
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async () => Response.json({
    session_id: sessionId, client_request_id: clientId, request_id: requestId, operation: "message", accepted: true,
    execution: { state: "unknown", delivery_state: "none", execution_owner_request_id: requestId },
  }));
  const card = <MessageBubble sessionId={sessionId} message={{
    role: "user", type: "text", seq: 0, content: "[bg-task-result]\nOriginal output",
    tool_input: { request_context: { source: "bg", request_id: requestId, return_client_id: clientId } },
  }} />;
  try {
    const initial = render(card);
    expect(await initial.findByText("Return execution unconfirmed")).toBeInTheDocument();
    initial.unmount();
    expect(await render(card).findByText("Return execution unconfirmed")).toBeInTheDocument();
  } finally {
    fetch.mockRestore();
  }
});

it.each([
  ["unknown", "confirmed", "Native input accepted · parent turn unconfirmed"],
  ["done", "confirmed", "Native input accepted · parent turn settled"],
  ["unknown", "unknown", "Native delivery unconfirmed"],
])("uses copied return evidence (%s, %s) without querying the fork", (state, deliveryState, label) => {
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  const fetch = vi.spyOn(globalThis, "fetch");
  try {
    const view = render(<MessageBubble sessionId="forked-session" message={{
      role: "user", type: "text", seq: 0, content: "[bg-task-result]\nOriginal output",
      tool_input: { request_context: {
        source: "bg", request_id: "original-background-result",
        copied_return: { state, delivery_state: deliveryState },
      } },
    }} />);
    expect(view.getByText(label)).toBeInTheDocument();
    expect(fetch).not.toHaveBeenCalled();
  } finally {
    fetch.mockRestore();
  }
});

it("anchors paged ACP text at its first row while live replacements change the full read", async () => {
  const sessionId = "live-acp";
  const runtime_metadata = { request_id: "r", attempt_id: "a", record: { version: 1 as const,
    source: { kind: "acp" as const, session_id: "root", root_session_id: "root" } } };
  const part = (seq: number, content: string, append = false) => ({
    role: "system" as const, type: "text", seq, content, runtime_metadata,
    tool_input: { acp_session_message: { message_id: "note", ...(append
      ? { mode: "append" } : { mode: "patch", replace_content: true }) } },
  });
  const preview = (seq: number, content: string, append = false) => ({ ...part(seq, content, append),
    body_state: "preview" as const, detail_ref: `/api/sessions/${sessionId}/messages/${seq}` });
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [preview(3, "tail…", true)], oldest_loaded_seq: 3,
    has_more_messages: true, next_message_seq: 4 });
  const store = useSessionStore.getState();
  store.prependMessages(sessionId, [part(1, "Start "), { role: "assistant", type: "text", seq: 2, content: "Between" }],
    1, false, { window: store.messageWindows[sessionId], beforeSeq: 3 });
  store.setActiveAttempt(sessionId, { request_id: "r", attempt_id: "a" });
  const bubble = () => {
    const rows = nativeChatMessages(useSessionStore.getState().messages[sessionId]);
    expect(rows.map((row) => row.seq)).toEqual([1, 2]);
    return <MessageBubble sessionId={sessionId} message={rows[0]} />;
  };
  const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(part(3, "tail", true)))
    .mockResolvedValueOnce(Response.json(part(4, "Replacement"))).mockResolvedValueOnce(Response.json(part(6, "Latest")));
  try {
    const view = render(bubble());
    const expand = async (content: string) => {
      fireEvent.click(view.getByRole("button", { name: "View full message" }));
      expect(await view.findByText(content)).toBeVisible();
    };
    const send = (row: Message) => {
      handleWsMessage({ ...row, type: "assistant_text", session_id: sessionId });
      view.rerender(bubble());
    };
    await expand("Start tail");
    send(preview(4, "Repl…"));
    send(part(5, " after", true));
    await expand("Replacement after");
    send(preview(6, "Lat…"));
    await expand("Latest");
    send(part(7, "Short"));
    expect(view.getByText("Short")).toBeVisible();
    expect(view.queryByRole("button", { name: /View full message|Show preview/ })).toBeNull();
    expect(fetch.mock.calls.map(([url]) => url)).toEqual([3, 4, 6].map((seq) =>
      `/api/sessions/${sessionId}/messages/${seq}?view=browser`));
  } finally {
    fetch.mockRestore();
  }
});

it.each(["old session URL", "wrong URL sequence", "wrong response sequence", "other ACP session", "other patch"])(
  "keeps the entire ACP preview when an append resolves to %s", async (error) => {
    const sessionId = "imported";
    const source = { kind: "acp" as const, session_id: "root", root_session_id: "root", connection_generation: "1" };
    const runtime_metadata = { request_id: "r", attempt_id: "a", record: { version: 1 as const, source } };
    const saved = (seq: number, content: string) => ({
      seq, content, role: "system" as const, type: "text", runtime_metadata,
      tool_input: { acp_session_message: { message_id: "note", ...(seq === 1
        ? { mode: "patch", replace_content: true } : { mode: "append" }) } },
    });
    const preview = (seq: number, content: string) => ({ ...saved(seq, content), body_state: "preview" as const,
      detail_ref: `/api/sessions/imported/messages/${seq}` });
    const last = preview(3, "end…");
    if (error === "old session URL") last.detail_ref = "/api/sessions/original/messages/3";
    if (error === "wrong URL sequence") last.detail_ref = "/api/sessions/imported/messages/2";
    const wrong = saved(3, "wrong");
    if (error === "wrong response sequence") wrong.seq = 1;
    if (error === "other ACP session") wrong.runtime_metadata = { ...runtime_metadata, record: {
      version: 1, source: { ...source, session_id: "other", root_session_id: "other" },
    } };
    if (error === "other patch") wrong.tool_input.acp_session_message.message_id = "different";
    const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(async (url) =>
      Response.json(String(url).includes("/messages/1?") ? saved(1, "complete") : wrong));
    try {
      useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
      const [message] = nativeChatMessages([preview(1, "start…"), saved(2, " + "), last]);
      const view = render(<MessageBubble sessionId={sessionId} message={message} />);
      fireEvent.click(view.getByRole("button", { name: "View full message" }));
      expect(await view.findByRole("alert")).toBeVisible();
      expect(view.getByText("start… + end…")).toBeVisible();
      expect(fetch.mock.calls.every(([url]) => /^\/api\/sessions\/imported\/messages\/[13]\?view=browser$/.test(String(url)))).toBe(true);
      if (!error.includes("URL")) {
        fetch.mockImplementation(async (url) => Response.json(String(url).includes("/messages/1?")
          ? saved(1, "complete") : saved(3, "tail")));
        fireEvent.click(view.getByRole("button", { name: "Retry full message" }));
        expect(await view.findByText("complete + tail")).toBeVisible();
      }
    } finally {
      fetch.mockRestore();
    }
  },
);

it.each(["first", "later"] as const)("loads the %s compaction preview by its saved sequence", async (position) => {
  const sessionId = "saved-compaction";
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root",
      connection_generation: "generation" },
  } };
  const base = { role: "system" as const, type: "native_compaction", runtime_metadata };
  const content = { mode: "update", compaction_id: "compact", during_resume: false, status: "completed" };
  const seq = position === "first" ? 1 : 8;
  const ref = `/api/sessions/${sessionId}/messages/${seq}`;
  const preview = { ...base, seq, body_state: "preview" as const, detail_ref: ref,
    content: { ...content, summary: [{ type: "text", text: "Retained summary available" }] } };
  const first = position === "first" ? preview : { ...base, seq: 1,
    content: { ...content, summary: [{ type: "text", text: "Previous summary" }] } };
  const latest = { ...base, seq: 9, content: { ...content, mode: "append", block: { type: "text", text: "Later append" } } };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: position === "first" ? [latest] : [preview, latest],
    oldest_loaded_seq: position === "first" ? 9 : 8, has_more_messages: true, next_message_seq: 10 });
  const store = useSessionStore.getState();
  store.prependMessages(sessionId, [first], 1, false, {
    window: store.messageWindows[sessionId], beforeSeq: position === "first" ? 9 : 8,
  });
  const fullText = "Saved summary beyond the preview. ".repeat(1000);
  const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json({
    ...base, seq, content: { ...content, summary: [{ type: "text", text: fullText }] },
  }));
  try {
    const [message] = nativeChatMessages(useSessionStore.getState().messages[sessionId]);
    expect(message.seq).toBe(1);
    const view = render(<MessageBubble sessionId={sessionId} message={message} />);
    fireEvent.click(view.getByText("Context compaction completed"));
    fireEvent.click(view.getByRole("button", { name: `View full saved compaction at message ${seq}` }));
    const body = await view.findByText(fullText.trim());
    expect(body.nextElementSibling).toHaveTextContent("Later append");
    expect(view.queryByText("Previous summary")).toBeNull();
    expect(fetch).toHaveBeenCalledWith(`${ref}?view=browser`, expect.anything());
  } finally {
    fetch.mockRestore();
  }
});

it("keeps a gap with its summary prefix across live delivery and reload until replacement", () => {
  const sessionId = "compaction-gap";
  const patch = (seq: number, id: string, fields: Record<string, unknown>) => ({
    role: "system" as const, type: "native_compaction", seq,
    runtime_metadata: { request_id: "r", attempt_id: "a", record: {
      version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
    } },
    content: { compaction_id: id, during_resume: true, ...fields },
  });
  const notice = "Part of this summary could not be collected.";
  const messages = [
    patch(1, "old", { mode: "append", block: { type: "text", text: "Retained prefix" } }),
    patch(2, "old", { mode: "append", block: { type: "summary_gap", name: notice } }),
    patch(3, "old", { mode: "update", status: "completed" }),
    patch(4, "new", { mode: "append", block: { type: "text", text: "New summary" }, during_resume: false }),
  ];
  const cards = () => <>{nativeChatMessages(useSessionStore.getState().messages[sessionId]).map(message =>
    <MessageBubble key={message.seq} sessionId={sessionId} message={message} />)}</>;
  for (const message of messages) handleWsMessage({ ...message, session_id: sessionId });
  const view = render(cards());
  const check = () => {
    expect(view.getByText("Retained prefix").closest("details")).toHaveTextContent(notice);
    expect(view.getByText("New summary").closest("details")).not.toHaveTextContent(notice);
  };
  check();
  act(() => applyTranscript(sessionId, { messages, next_message_seq: 5, oldest_loaded_seq: 1, has_more_messages: false }));
  view.rerender(cards());
  check();
  act(() => handleWsMessage({ ...patch(5, "old", { mode: "update", status: "completed",
    summary: [{ type: "text", text: "Complete replacement" }] }), session_id: sessionId }));
  view.rerender(cards());
  expect(view.getByText("Complete replacement")).toBeInTheDocument();
  expect(view.queryByText(notice)).toBeNull();
  expect(view.queryByText("Retained prefix")).toBeNull();
});

it("keeps compaction status unknown on an append-only page", () => {
  const sessionId = "compaction-append-page";
  applyTranscript(sessionId, { messages: [{
    role: "system", type: "native_compaction", seq: 2,
    runtime_metadata: { request_id: "r", attempt_id: "a", record: {
      version: 1, source: { kind: "acp", session_id: "root", root_session_id: "root" },
    } },
    content: { compaction_id: "compaction", during_resume: false, mode: "append", block: { type: "text", text: "Tail only" } },
  }], oldest_loaded_seq: 2, has_more_messages: true, next_message_seq: 3 });
  const [message] = nativeChatMessages(useSessionStore.getState().messages[sessionId]);
  const view = render(<MessageBubble sessionId={sessionId} message={message} />);
  expect(view.getByText("Context compaction")).toBeInTheDocument();
  expect(view.queryByText("Compacting context")).toBeNull();
});

it("hides saved compaction detail on the first commit of a replacement message window", async () => {
  const sessionId = "compaction-window";
  const detail_ref = `/api/sessions/${sessionId}/messages/1`;
  const record = {
    role: "system" as const, type: "native_compaction", seq: 1,
    runtime_metadata: { request_id: "r", attempt_id: "a", record: {
      version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
    } },
  };
  const patch = { compaction_id: "compact", during_resume: false, mode: "update", status: "completed" };
  const preview = (text: string) => ({ ...record, body_state: "preview" as const, detail_ref,
    content: { ...patch, summary: [{ type: "text", text }] } });
  const commits: string[] = [];
  function Observed({ newer = false }: { newer?: boolean }) {
    const node = useRef<HTMLDivElement>(null);
    const [message] = nativeChatMessages(useSessionStore.getState().messages[sessionId]);
    useLayoutEffect(() => {
      if (newer) commits.push(node.current?.textContent ?? "");
    }, [newer]);
    return <div ref={node}><MessageBubble sessionId={sessionId} message={message} /></div>;
  }
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [preview("Old preview")], next_message_seq: 2 });
  const initialWindow = useSessionStore.getState().messageWindows[sessionId];
  const full = "Original window full text";
  const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json({
    ...record, content: { ...patch, summary: [{ type: "text", text: full }] },
  }));
  try {
    const view = render(<Observed />);
    fireEvent.click(view.getByText("Context compaction completed"));
    fireEvent.click(view.getByRole("button", { name: "View full saved compaction at message 1" }));
    await view.findByText(full);
    act(() => {
      applyTranscript(sessionId, { messages: [preview("New preview")], next_message_seq: 2 });
      useSessionStore.setState((state) => ({
        messageWindows: { ...state.messageWindows, [sessionId]: Symbol() },
      }));
      view.rerender(<Observed newer />);
    });
    expect(useSessionStore.getState().messageWindows[sessionId]).not.toBe(initialWindow);
    expect(commits[0]).toContain("New preview");
    expect(commits[0]).not.toContain(full);
  } finally {
    fetch.mockRestore();
  }
});

it.each(["current", "prior"])("shows saved Antigravity form replies from %s with the other array absent", (location) => {
  const original = { method: "elicitation/create", connection_generation: "generation", delivery: "drained",
    protocol_action: "cancel" };
  const replies = [
    { ...original, rpc_key: "a", local_choice: "unsupported", reason: "unsupported_schema" },
    { ...original, rpc_key: "b", local_choice: "accept", question_id: "form-1", reason: "parent_stopped" },
  ];
  const evidence = { version: 1, [location]: location === "current" ? replies : [{ replies }] };
  const view = render(<MessageBubble sessionId="session" formPrompts={new Map([["form-1", "Choose a test value."]])}
    message={{ role: "system", type: "result", outcome: { operation: "message", status: "interrupted", recovery: {} },
      tool_input: { native_response_evidence: evidence } }} />);
  const rows = view.getAllByRole("listitem");
  expect(rows[0]).toHaveTextContent("The form could not be presented without losing information.");
  expect(rows[0]).toHaveTextContent("Cancel was written to Antigravity.");
  expect(rows[1]).toHaveTextContent("Choose a test value.");
  expect(rows[1]).toHaveTextContent("Your Accept choice was saved.");
  expect(rows[1]).toHaveTextContent("Cancel was written to Antigravity.");
});

it("replays a live tool patch after an older opening body arrives", async () => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const sessionId = "tool-full-opening";
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root", input_group_id: "group" },
  } };
  const original = { role: "assistant" as const, type: "tool_use", seq: 2, tool_name: "Original call",
    tool_input: { OldArgument: "Old value", command: "old command" }, runtime_metadata };
  const ref = `/api/sessions/${sessionId}/messages/2`;
  let resolve!: (response: Response) => void;
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise((done) => { resolve = done; }));
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [{ ...original, body_state: "preview", detail_ref: ref }], next_message_seq: 3 });
  const displayed = () => nativeChatMessages(useSessionStore.getState().messages[sessionId])[0];
  const view = render(<MessageBubble sessionId={sessionId} message={displayed()} />);
  try {
    fireEvent.click(view.getByRole("button", { name: /Original call/ }));
    expect(fetch).toHaveBeenCalledWith(`${ref}?view=browser`, expect.anything());
    act(() => handleWsMessage({ type: "tool_patch", session_id: sessionId, seq: 3, runtime_metadata,
      content: { mode: "update", name: "Current call", raw_input: false } }));
    view.rerender(<MessageBubble sessionId={sessionId} message={displayed()} />);
    expect(view.getByText("false")).toBeVisible();
    expect(view.queryByText("old command")).toBeNull();
    await act(async () => { resolve(Response.json(original)); });
    expect(view.getByRole("button", { name: /Current call/ })).toBeVisible();
    expect(view.getByText("false")).toBeVisible();
    expect(view.queryByText(/OldArgument/)).toBeNull();
  } finally {
    fetch.mockRestore();
  }
});

it("completes a saved late patch in the same tool card", async () => {
  const sessionId = "tool-full-update";
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const detail_ref = `/api/sessions/${sessionId}/messages/4`;
  const patch = { role: "tool" as const, type: "tool_patch", seq: 4, runtime_metadata };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [
    { type: "tool_use", role: "assistant", seq: 2, tool_name: "Inspect file", runtime_metadata },
    { type: "tool_result", role: "tool", seq: 3, content: "Old result", runtime_metadata },
    { ...patch, content: { mode: "update" }, detail_ref, body_state: "preview", tool_patch_omitted: ["raw_output"] },
  ], next_message_seq: 5 });
  const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json({
    ...patch, content: { mode: "update", raw_output: "Full saved output" },
  }));
  try {
    const [call] = nativeChatMessages(useSessionStore.getState().messages[sessionId]);
    const view = render(<MessageBubble sessionId={sessionId} message={call} />);
    fireEvent.click(view.getByRole("button", { name: /Inspect file/ }));
    expect(view.getByRole("button", { name: /^Result/ })).toHaveTextContent("available in the saved update");
    fireEvent.click(view.getByRole("button", { name: "View full message" }));
    await waitFor(() => expect(view.getByRole("button", { name: /^Result/ })).toHaveTextContent("Full saved output"));
    expect(fetch).toHaveBeenCalledWith(`${detail_ref}?view=browser`, expect.anything());
  } finally {
    fetch.mockRestore();
  }
});

it("clears a stored tool name, arguments and independent output on explicit null", () => {
  const sessionId = "clear-tool";
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [
    { type: "tool_use", role: "assistant", seq: 2, tool_name: "Old name", tool_input: { argument: 1 }, runtime_metadata },
    { type: "tool_result", role: "tool", seq: 3, content: "Old result", runtime_metadata, tool_input: { acp_output: "raw_output" } },
    { type: "tool_patch", role: "tool", seq: 4, runtime_metadata,
      content: { mode: "update", name: null, raw_input: null, raw_output: null } },
  ], next_message_seq: 5 });
  const [call] = nativeChatMessages(useSessionStore.getState().messages[sessionId]);
  const view = render(<MessageBubble sessionId={sessionId} message={call} />);
  fireEvent.click(view.getByRole("button", { name: /ACP tool/ }));
  expect(view.queryByText("Old name")).toBeNull();
  expect(view.container.querySelector(".msg-tool .tool-detail")).toBeNull();
  expect(view.getByRole("button", { name: /^Result/ })).not.toHaveTextContent(/null|Old result/);
});

it("reconstructs a sparse cold tool and keeps it open as the original history is loaded", () => {
  const sessionId = "cold-tool-history";
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const opening = { type: "tool_use", role: "assistant" as const, seq: 2, tool_name: "Original name", runtime_metadata };
  const result = { type: "tool_result", role: "tool" as const, seq: 3, content: "Old result", runtime_metadata };
  const firstPatch = { type: "tool_patch", role: "tool" as const, seq: 4, runtime_metadata,
    content: { mode: "update", name: "Inspect file", raw_input: [0, false, ""], raw_output: false } };
  const lastPatch = { type: "tool_patch", role: "tool" as const, seq: 15, runtime_metadata,
    content: { mode: "update", content: [] }, tool_context: [opening, result, firstPatch] };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [{ type: "text", role: "assistant", seq: 14, content: "Later text" }, lastPatch],
    oldest_loaded_seq: 14, next_message_seq: 16, has_more_messages: true });
  const display = () => nativeChatMessages(useSessionStore.getState().messages[sessionId]);
  expect(display().map((row) => row.seq)).toEqual([2, 14]);
  const call = () => display()[0];
  const view = render(<MessageBubble sessionId={sessionId} message={call()} />);
  fireEvent.click(view.getByRole("button", { name: /Inspect file/ }));
  expect(view.container.querySelector(".msg-tool .tool-detail")).toHaveTextContent("false");
  expect(view.getByRole("button", { name: /^Result/ })).toHaveTextContent("false");
  const state = useSessionStore.getState();
  expect(state.oldestSeq[sessionId]).toBe(14);
  expect(state.lastAppliedSeq[sessionId]).toBe(15);
  act(() => state.prependMessages(sessionId, [opening, result, firstPatch], 2, false,
    { window: state.messageWindows[sessionId], beforeSeq: 14 }));
  view.rerender(<MessageBubble sessionId={sessionId} message={call()} />);
  expect(view.getByRole("button", { name: /Inspect file/ })).toHaveAttribute("aria-expanded", "true");
  expect(useSessionStore.getState().messages[sessionId].map((row) => row.seq)).toEqual([2, 3, 4, 14, 15]);
});

it.each([false, true])("fills in a live late patch whose opening preceded the window, preview=%s", async (clipped) => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const sessionId = "cold-live-tool";
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const patch = { role: "tool" as const, type: "tool_patch", seq: 16, runtime_metadata,
    content: { mode: "update", ...(!clipped && { name: "Current name" }) },
    ...(clipped && { body_state: "preview" as const, detail_ref: `/api/sessions/${sessionId}/messages/16`,
      tool_patch_omitted: ["raw_output"] as const }),
  };
  const opening = { role: "assistant", type: "tool_use", seq: 2, runtime_metadata, tool_name: "Earlier name",
    tool_input: { retained: 0 } };
  const result = { role: "tool", type: "tool_result", seq: 3, runtime_metadata, content: "Earlier saved output" };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [{ type: "text", role: "assistant", seq: 15, content: "Current window" }],
    oldest_loaded_seq: 15, next_message_seq: 16, has_more_messages: true });
  handleWsMessage({ ...patch, session_id: sessionId });
  const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValue(Response.json({
    message: patch, predecessors: [opening, result], references: [],
  }));
  try {
    const call = nativeChatMessages(useSessionStore.getState().messages[sessionId]).find((row) => row.type === "tool_use")!;
    const view = render(<MessageBubble sessionId={sessionId} message={call} />);
    fireEvent.click(clipped ? await view.findByRole("button", { name: /Earlier name/ })
      : view.getByRole("button", { name: /Current name/ }));
    expect(await view.findByText(/"retained": 0/, { selector: ".tool-detail" })).toBeVisible();
    expect(view.getByRole("button", { name: /^Result/ })).toHaveTextContent(clipped ? "available in the saved update" : "Earlier saved output");
    expect(useSessionStore.getState().messages[sessionId].map((row) => row.seq)).toEqual([15, 16]);
    await waitFor(() => expect(nativeChatMessages(useSessionStore.getState().messages[sessionId])
      .map((row) => row.seq)).toEqual([2, 15]));
    expect(fetch).toHaveBeenCalledWith(`/api/sessions/${sessionId}/messages/16/tool-context`, expect.anything());
  } finally {
    fetch.mockRestore();
  }
});

it("recovers a live settlement and displays a structured result from a cold window", async () => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const sessionId = "cold-settlement";
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const opening = { role: "assistant" as const, type: "tool_use", seq: 2, runtime_metadata, tool_name: "Earlier name" };
  const result = { role: "tool" as const, type: "tool_result", seq: 9, runtime_metadata, content: { structured: false } };
  const text = { role: "assistant" as const, type: "text", seq: 8, content: "Later text" };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [text], oldest_loaded_seq: 8, next_message_seq: 9, has_more_messages: true });
  const unavailable = { role: "tool", type: "notice", seq: 9, identity_unavailable: true };
  const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json({ message: unavailable }))
    .mockResolvedValueOnce(Response.json({ message: result, predecessors: [opening], references: [] }));
  try {
    handleWsMessage({ type: "tool_result", session_id: sessionId, seq: result.seq, output: result.content, runtime_metadata });
    const display = () => nativeChatMessages(useSessionStore.getState().messages[sessionId]);
    const view = render(<MessageBubble sessionId={sessionId} message={display()[1]} />);
    expect(await view.findByRole("alert")).toHaveTextContent(/saved tool opening/i);
    fireEvent.click(view.getByRole("button", { name: "Retry saved tool history" }));
    await waitFor(() => expect(display().map((row) => row.seq)).toEqual([2, 8]));
    expect(view.getByRole("button", { name: /Earlier name/ })).toBeVisible();
    expect(fetch).toHaveBeenCalledTimes(2);
    applyTranscript(sessionId, { messages: [text, { role: "tool", type: "tool_patch", seq: 10, runtime_metadata,
      content: { mode: "update", name: "Cold tool" }, tool_context: [opening, result] }],
    oldest_loaded_seq: 8, next_message_seq: 11, has_more_messages: true });
    view.rerender(<MessageBubble sessionId={sessionId} message={display()[0]} />);
    fireEvent.click(view.getByRole("button", { name: /Cold tool/ }));
    expect(view.getByRole("button", { name: /^Result/ })).toHaveTextContent('"structured": false');
    expect(useSessionStore.getState().messages[sessionId].map((row) => row.seq)).toEqual([8, 10]);
  } finally {
    fetch.mockRestore();
  }
});

it("keeps an observed tool field when an equal-sequence snapshot omits it", async () => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const sessionId = "equal-tool-snapshot";
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const opening = { role: "assistant" as const, type: "tool_use", seq: 1, runtime_metadata, tool_name: "Inspect" };
  const patch = { role: "tool" as const, type: "tool_patch", seq: 2, runtime_metadata };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [opening], oldest_loaded_seq: 1, next_message_seq: 2 });
  handleWsMessage({ ...patch, session_id: sessionId, content: { mode: "update", raw_input: { preserved: false } } });
  const show = () => nativeChatMessages(useSessionStore.getState().messages[sessionId])[0];
  const view = render(<MessageBubble sessionId={sessionId} message={show()} />);
  fireEvent.click(view.getByRole("button", { name: /Inspect/ }));
  expect(view.getByText(/"preserved": false/)).toBeVisible();
  act(() => applyTranscript(sessionId, { messages: [opening, { ...patch, body_state: "preview",
    detail_ref: `/api/sessions/${sessionId}/messages/2`, tool_patch_omitted: ["raw_input"], content: { mode: "update" } }],
  oldest_loaded_seq: 1, next_message_seq: 3 }));
  view.rerender(<MessageBubble sessionId={sessionId} message={show()} />);
  expect(view.getByText(/"preserved": false/)).toBeVisible();
  expect(useSessionStore.getState().lastAppliedSeq[sessionId]).toBe(2);
});

it.each([false, true])("keeps a result in an equal-sequence snapshot that clips structured=%s output and arguments", async (structured) => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const sessionId = "equal-result-snapshot";
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const opening = { role: "assistant" as const, type: "tool_use", seq: 1, runtime_metadata, tool_name: "Inspect" };
  const ref = `/api/sessions/${sessionId}/messages/211`;
  const longer = structured ? { saved: "x".repeat(600) } : "x".repeat(600) + "kept result body…";
  const shorter = structured ? "Structured content omitted from preview. Open the full saved message." : "x".repeat(507) + "…";
  const expected = typeof longer === "string" ? longer : JSON.stringify(longer, null, 2);
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [{ seq: 210, type: "text", role: "assistant", content: "Later text" }],
    oldest_loaded_seq: 210, next_message_seq: 211 });
  handleWsMessage({ type: "tool_result", session_id: sessionId, seq: 211, runtime_metadata,
    output: longer, body_state: "preview", detail_ref: ref, tool_input: { preserved: false } });
  expect(useSessionStore.getState().messages[sessionId].at(-1)?.content).toBe(expected);
  applyTranscript(sessionId, { messages: [{ seq: 211, type: "tool_result", role: "tool", runtime_metadata,
    content: shorter, body_state: "preview", detail_ref: ref, tool_context: [opening], tool_input: { preview: "Open full" },
    tool_preview_omitted: structured ? ["content", "tool_input"] : ["tool_input"] }],
    oldest_loaded_seq: 211, next_message_seq: 212, has_more_messages: true });
  const [call] = nativeChatMessages(useSessionStore.getState().messages[sessionId]);
  expect(call.seq).toBe(1);
  expect(call.tool_output_message?.content).toBe(expected);
  expect(call.tool_output_message?.tool_input).toEqual({ preserved: false });
  expect(useSessionStore.getState().oldestSeq[sessionId]).toBe(210);
  expect(useSessionStore.getState().lastAppliedSeq[sessionId]).toBe(211);
});

it("keeps a real preview parameter when both observations omit other input", async () => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const sessionId = "overlapping-tool-previews";
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const ref = `/api/sessions/${sessionId}/messages/4`;
  const preview = { body_state: "preview" as const, detail_ref: ref, tool_preview_omitted: ["tool_input" as const] };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [], oldest_loaded_seq: null, next_message_seq: 4 });
  handleWsMessage({ type: "tool_use", session_id: sessionId, seq: 4, runtime_metadata,
    tool: "Read", input: { preview: "real argument", retained: false }, ...preview });
  expect(useSessionStore.getState().messages[sessionId][0]?.tool_input).toEqual({ preview: "real argument", retained: false });
  applyTranscript(sessionId, { messages: [{ seq: 4, type: "tool_use", role: "assistant", runtime_metadata,
    tool_name: "Read", tool_input: { preview: "Structured content omitted from preview. Open the full saved message." },
    ...preview }], oldest_loaded_seq: 4, next_message_seq: 5 });
  expect(useSessionStore.getState().messages[sessionId][0]?.tool_input).toEqual({ preview: "real argument", retained: false });
});

it("reads deferred context after a narrower snapshot loses a previously loaded update", async () => {
  const sessionId = "tool-context-after-window";
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const opening = { role: "assistant" as const, type: "tool_use", seq: 1, runtime_metadata, tool_name: "Read",
    tool_input: { file_path: "/old-read" } };
  const patch = { role: "tool" as const, type: "tool_patch", seq: 2, runtime_metadata,
    content: { mode: "update", raw_input: { file_path: "/new-read" } } };
  const result = { role: "tool" as const, type: "tool_result", seq: 4, content: "Saved result", runtime_metadata };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  // The retained historical prefix has a gap and cannot span the new window.
  applyTranscript(sessionId, { messages: [patch, { ...result, tool_context: [opening] }],
    oldest_loaded_seq: 2, next_message_seq: 5 });
  const show = () => nativeChatMessages(useSessionStore.getState().messages[sessionId])[0];
  expect(show().tool_raw_input).toEqual({ file_path: "/new-read" });
  let resolve!: (response: Response) => void;
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise((done) => { resolve = done; }));
  try {
    applyTranscript(sessionId, { messages: [{ ...result, tool_context_deferred: true }],
      oldest_loaded_seq: 4, next_message_seq: 5, has_more_messages: true });
    const view = render(<MessageBubble sessionId={sessionId} message={show()} />);
    expect(view.queryByText(/old-read/)).toBeNull();
    expect(fetch).toHaveBeenCalledWith(`/api/sessions/${sessionId}/messages/4/tool-context`, expect.anything());
    await act(async () => resolve(Response.json({ message: result, predecessors: [opening, patch], references: [] })));
    expect(view.getByRole("button", { name: /Read/ })).toHaveTextContent("/new-read");
    expect(useSessionStore.getState().oldestSeq[sessionId]).toBe(4);
  } finally {
    fetch.mockRestore();
  }
});

it("shows saved ACP output and capture from a settlement page, then follows an explicit clear", () => {
  const sessionId = "bounded-acp-tool";
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const opening = { role: "assistant" as const, type: "tool_use", seq: 1, runtime_metadata, tool_name: "Read" };
  const patch = { role: "tool" as const, type: "tool_patch", seq: 2, runtime_metadata,
    content: { mode: "update", raw_output: "First line\nLast line", content: [{ type: "content",
      content: { type: "resource_link", uri: "file:///saved.txt" } }] },
    tool_input: { output_capture: { raw_output: { state: "head_tail", received_chars: 80, omitted_chars: 60 } } } };
  const result = { role: "tool" as const, type: "tool_result", seq: 3, content: "", runtime_metadata,
    tool_input: { acp_output: "raw_output" }, tool_context: [opening, patch] };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [result], oldest_loaded_seq: 3, next_message_seq: 4, has_more_messages: true });
  const show = () => nativeChatMessages(useSessionStore.getState().messages[sessionId])[0];
  const view = render(<MessageBubble sessionId={sessionId} message={show()} />);
  fireEvent.click(view.getByRole("button", { name: /Result/ }));
  const stdout = view.getByText(/First line/);
  expect(stdout).toHaveTextContent("Last line");
  const detail = stdout.closest(".tool-detail");
  expect(detail).toHaveTextContent("file:///saved.txt");
  expect(detail).toHaveTextContent("60 of 80 characters omitted");
  expect(detail?.textContent).toBe("First line\nLast line\n\n" + JSON.stringify(patch.content.content, null, 2) +
    "\n\n60 of 80 characters omitted from saved output.");

  const cleared = { role: "tool" as const, type: "tool_patch", seq: 4, runtime_metadata,
    content: { mode: "update", raw_output: null } };
  applyTranscript(sessionId, { messages: [result, cleared], oldest_loaded_seq: 3, next_message_seq: 5, has_more_messages: true });
  view.rerender(<MessageBubble sessionId={sessionId} message={show()} />);
  expect(view.queryByText(/First line|characters omitted/)).toBeNull();
  expect(view.getByText(/file:\/\/\/saved.txt/)).toBeVisible();
});

it("shows capture counts when expanding a stopped ACP call after reload", () => {
  const sessionId = "stopped-acp-read";
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const opening = { role: "assistant" as const, type: "tool_use", seq: 1, runtime_metadata, tool_name: "Read" };
  const patch = { role: "tool" as const, type: "tool_patch", seq: 2, runtime_metadata,
    content: { mode: "update", raw_output: "Saved head\nSaved tail", content: [{ type: "content",
      content: { type: "resource_link", uri: "file:///stopped.txt" } }] },
    tool_input: { output_capture: { raw_output: { state: "head_tail", received_chars: 1000, omitted_chars: 980 } } } };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [opening, patch], oldest_loaded_seq: 1, next_message_seq: 3 });
  const [message] = nativeChatMessages(useSessionStore.getState().messages[sessionId]);
  const view = render(<MessageBubble sessionId={sessionId} message={message} />);
  fireEvent.click(view.getByRole("button", { name: /Read/ }));
  expect(view.getByText(/Saved head/)).toHaveTextContent("Saved tail");
  expect(view.getByText(/Saved head/)).toHaveTextContent("980 of 1000 characters omitted");
  expect(view.getAllByText(/file:\/\/\/stopped.txt/)).toHaveLength(1);
});

it.each([[undefined, "Tool did not report output."], [null, "Tool reported null output."],
  ["", "Tool reported empty output."]])("distinguishes ACP output state %s in expanded details", (output, expected) => {
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const bubble = render(<MessageBubble sessionId="acp-states" message={{ role: "tool", type: "tool_result", seq: 3, content: "", runtime_metadata,
    tool_input: { acp_output: output === undefined ? "content" : "raw_output" },
    ...(output !== undefined && { tool_raw_output: output }),
  }} />);
  fireEvent.click(bubble.getByRole("button", { name: /Result/ }));
  expect(bubble.getByText(expected)).toBeVisible();
});

it("preserves known fields only for predecessors the narrower snapshot still identifies", () => {
  const sessionId = "narrowed-tool-predecessors";
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const name = `Read ${"long ".repeat(300).trimEnd()}`;
  const opening = { role: "assistant" as const, type: "tool_use", seq: 1, runtime_metadata, tool_name: name,
    tool_input: { file_path: "/observed-path", preview: "Known argument" },
    tool_preview_omitted: ["tool_input" as const], body_state: "preview" as const,
    detail_ref: `/api/sessions/${sessionId}/messages/1` };
  const patch = { role: "tool" as const, type: "tool_patch", seq: 2, runtime_metadata,
    content: { mode: "update", raw_output: false } };
  const result = { role: "tool" as const, type: "tool_result", seq: 4, content: "Saved result", runtime_metadata };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [patch, { ...result, tool_context: [opening] }],
    oldest_loaded_seq: 2, next_message_seq: 5 });
  applyTranscript(sessionId, { messages: [{ ...result, tool_context: [{ ...opening, tool_input: {},
    tool_name: `${name.slice(0, 507)}…` }],
    tool_context_refs: [{ type: "tool_patch", seq: 2, patch_mode: "update", tool_patch_omitted: ["raw_output"],
      detail_ref: `/api/sessions/${sessionId}/messages/2` }] }],
    oldest_loaded_seq: 4, next_message_seq: 5, has_more_messages: true });
  const [shown] = nativeChatMessages(useSessionStore.getState().messages[sessionId]);
  const view = render(<MessageBubble sessionId={sessionId} message={shown} />);
  expect(view.getByRole("button", { name: /Read/ })).toHaveTextContent("/observed-path");
  expect(shown.tool_name).toBe(name);
  expect(shown.tool_output_message?.tool_raw_output).toBe(false);
  expect(useSessionStore.getState().messages[sessionId].map(({ seq }) => seq)).toEqual([4]);
  expect(useSessionStore.getState().oldestSeq[sessionId]).toBe(4);
});

it.each(["new service", "same service"])("restarts pending tool context after a batched reconnect to %s", async (service) => {
  const sessionId = "retired-tool-history";
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const opening = { role: "assistant" as const, type: "tool_use", seq: 1, runtime_metadata, tool_name: "Old service" };
  const patch = { role: "tool" as const, type: "tool_patch", seq: 8, runtime_metadata, content: { mode: "update", name: "Inspect" } };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned", connected: true, dispatchGeneration: "old" });
  applyTranscript(sessionId, { messages: [patch], oldest_loaded_seq: 8, next_message_seq: 9, has_more_messages: true });
  const window = useSessionStore.getState().messageWindows[sessionId];
  let resolveOld!: (value: unknown) => void;
  const json = vi.fn(() => new Promise((resolve) => { resolveOld = resolve; }));
  let resolveCurrent!: (response: Response) => void;
  const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce({ ok: true, json } as unknown as Response)
    .mockImplementationOnce(() => new Promise((resolve) => { resolveCurrent = resolve; }));
  try {
    const show = () => nativeChatMessages(useSessionStore.getState().messages[sessionId])[0];
    render(<MessageBubble sessionId={sessionId} message={show()} />);
    await waitFor(() => expect(json).toHaveBeenCalledTimes(1));
    const signal = fetch.mock.calls[0][1]!.signal;
    act(() => {
      useSessionStore.setState({ connected: false });
      useSessionStore.setState({ connected: true, dispatchGeneration: service === "new service" ? "new" : "old" });
    });
    await act(async () => resolveOld({ message: patch, predecessors: [opening], references: [] }));
    expect(signal?.aborted).toBe(true);
    expect(useSessionStore.getState().messageWindows[sessionId]).toBe(window);
    expect(show().seq).toBe(8);
    expect(fetch).toHaveBeenCalledTimes(2);
    await act(async () => resolveCurrent(Response.json({ message: patch, predecessors: [
      { ...opening, tool_name: "Current saved opening" },
    ], references: [] })));
    expect(show().seq).toBe(1);
  } finally {
    fetch.mockRestore();
  }
});

it("withholds earlier tool fields during deferred history, then shows the saved update", async () => {
  const sessionId = "deferred-tool-history";
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const opening = { role: "assistant" as const, type: "tool_use", seq: 1, runtime_metadata, tool_name: "Read",
    tool_input: { file_path: "/old-read" } };
  const patch = { role: "tool" as const, type: "tool_patch", seq: 2, runtime_metadata,
    content: { mode: "update", raw_input: { file_path: "/new-read" } } };
  const result = { role: "tool" as const, type: "tool_result", seq: 3, content: "Saved result", runtime_metadata };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { messages: [opening, { ...result, tool_context_deferred: true }],
    oldest_loaded_seq: 1, next_message_seq: 4 });
  let resolve!: (response: Response) => void;
  const fetch = vi.spyOn(globalThis, "fetch").mockImplementation(() => new Promise((done) => { resolve = done; }));
  try {
    const show = () => nativeChatMessages(useSessionStore.getState().messages[sessionId])[0];
    const view = render(<MessageBubble sessionId={sessionId} message={show()} />);
    fireEvent.click(view.getByRole("button", { name: /ACP tool/ }));
    expect(view.getByRole("status")).toHaveTextContent("Loading earlier saved tool fields");
    expect(view.queryByText(/old-read/)).toBeNull();
    await act(async () => resolve(Response.json({ message: result, predecessors: [opening, patch], references: [] })));
    expect(view.getByRole("button", { name: /Read/ })).toHaveTextContent("/new-read");
    expect(view.queryByText(/old-read/)).toBeNull();
    expect(useSessionStore.getState().lastAppliedSeq[sessionId]).toBe(3);
  } finally {
    fetch.mockRestore();
  }
});

it.each([false, true])("loads only the matching original body behind a compact tool reference (conflict=%s)", async (conflict) => {
  const sessionId = "compact-tool-context";
  const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root" },
  } };
  const ref = `/api/sessions/${sessionId}/messages/3`;
  const opening = { role: "assistant" as const, type: "tool_use", seq: 1, runtime_metadata, tool_name: "Inspect" };
  const result = { role: "tool" as const, type: "tool_result", seq: 2, runtime_metadata, content: "Saved settlement" };
  const detailed = { role: "tool", type: "tool_patch", seq: 3,
    runtime_metadata: conflict ? { ...runtime_metadata, attempt_id: "different" } : runtime_metadata,
    content: { mode: "update", raw_input: { recovered: false }, raw_output: "Earlier output" } };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  applyTranscript(sessionId, { oldest_loaded_seq: 5, next_message_seq: 6, has_more_messages: true, messages: [
    { role: "tool", type: "tool_patch", seq: 5, runtime_metadata, content: { mode: "update", raw_output: "Newest output" },
      tool_context: [opening, result], tool_context_refs: [{ type: "tool_patch", seq: 3, detail_ref: ref,
        patch_mode: "update", tool_patch_omitted: ["raw_input", "raw_output"] }] },
  ] });
  const [call] = nativeChatMessages(useSessionStore.getState().messages[sessionId]);
  expect(call.seq).toBe(1);
  const fetch = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(Response.json(detailed))
    .mockResolvedValueOnce(Response.json({ ...detailed, runtime_metadata }));
  try {
    const view = render(<MessageBubble sessionId={sessionId} message={call} />);
    fireEvent.click(view.getByRole("button", { name: /Inspect/ }));
    fireEvent.click(view.getByRole("button", { name: "View full message" }));
    if (conflict) {
      expect(await view.findByRole("alert")).toHaveTextContent("does not match this call");
      expect(view.queryByText(/"recovered": false/, { selector: ".tool-detail" })).toBeNull();
      fireEvent.click(view.getByRole("button", { name: "Retry full message" }));
    }
    expect(await view.findByText(/"recovered": false/, { selector: ".tool-detail" })).toBeVisible();
    expect(view.getByRole("button", { name: /^Result/ })).toHaveTextContent("Newest output");
    expect(fetch.mock.calls.map(([url]) => url)).toEqual(Array(conflict ? 2 : 1).fill(`${ref}?view=browser`));
    expect(useSessionStore.getState().oldestSeq[sessionId]).toBe(5);
  } finally {
    fetch.mockRestore();
  }
});

it.each([
  { replacement: [], expected: "[]" },
  { replacement: [{ type: "content", content: { type: "text", text: "New body" } }], expected: "New body" },
  { replacement: [], raw: false, expected: "false" },
  { replacement: [], raw: "Independent raw result", expected: "Independent raw result" },
  { replacement: [], savedRaw: "Independent earlier output", expected: "Independent earlier output" },
])("renders the current ACP output after replacing content with $replacement", ({ replacement, raw, savedRaw, expected }) => {
  const sessionId = "cold-acp-output";
  const runtime_metadata = { request_id: "request", attempt_id: "attempt", tool_call_id: "call", record: {
    version: 1 as const, source: { kind: "acp" as const, session_id: "root", root_session_id: "root", input_group_id: "group" },
  } };
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned" });
  const result = { type: "tool_result", role: "tool" as const, seq: 5, content: savedRaw ?? "Old body", runtime_metadata,
    tool_input: { acp_output: savedRaw ? "raw_output" : "content" } };
  const patch = { type: "tool_patch", role: "tool" as const, seq: 6, runtime_metadata,
    content: { mode: "update", name: "Inspect cold", content: replacement, raw_input: [0, ""],
      ...(raw !== undefined && { raw_output: raw }) } };
  applyTranscript(sessionId, { messages: [result, patch], next_message_seq: 7, oldest_loaded_seq: 5, has_more_messages: true });
  const [call] = nativeChatMessages(useSessionStore.getState().messages[sessionId]);
  const view = render(<MessageBubble sessionId={sessionId} message={call} />);
  const button = view.getByRole("button", { name: /Inspect cold/ });
  fireEvent.click(button);
  expect(view.container.querySelector(".msg-tool .tool-detail")?.textContent).toBe('[\n  0,\n  ""\n]');
  expect(view.getByRole("button", { name: /^Result/ })).toHaveTextContent(expected);
  expect(view.queryByText("Old body")).toBeNull();
});

it.each([
  ["unproven", "Done", "The reply is unavailable."],
  ["empty", "Done", ""],
  ["refusal", "Failed", "Antigravity prompt ended: refusal"],
] as const)("renders the original AGY %s result live and after reload", async (key, label, note) => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const sample = agyOutcomes[key];
  const sid = sample.event.session_id;
  useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
  handleWsMessage(sample.event);
  const live = useSessionStore.getState().messages[sid][0];
  const view = render(<MessageBubble sessionId={sid} message={live} />);
  const checkResult = () => {
    expect(view.getByText(label)).toBeVisible();
    if (note) expect(view.getByText(note, { exact: false })).toBeVisible();
    if (key !== "unproven") expect(view.queryByText("The reply is unavailable.")).toBeNull();
  };
  checkResult();
  act(() => {
    useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
    expect(applyTranscript(sid, { messages: [sample.message], next_message_seq: sample.next_message_seq })).toBe(true);
  });
  const restored = useSessionStore.getState().messages[sid][0];
  view.rerender(<MessageBubble sessionId={sid} message={restored} />);
  checkResult();
});

const nativeRuntime = (item_id: string) => ({ request_id: "request", attempt_id: "attempt", native: {
  thread_id: "root", turn_id: "turn", root_thread_id: "root", root_turn_id: "turn", item_id } });

const fileChangeResult = {
  changes: [
    { diff: "+native patch", kind: "update", move_path: "moved.py" },
    { diff: "+added line", kind: "add" },
    { diff: "-deleted line", kind: "delete" },
  ],
  status: "completed",
};

it("starts native file change results at diff without a path field", async () => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const sessionId = "live-patch";
  useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
  handleWsMessage({ type: "tool_result", session_id: sessionId, seq: 1, tool_use_id: fileChange.item.id,
    runtime_metadata: nativeRuntime(fileChange.item.id), tool_input: { native_item: fileChange.item },
    output: JSON.stringify(fileChange), is_error: false });
  const message = useSessionStore.getState().messages[sessionId][0];
  expect(message.tool_name).toBeUndefined();
  const view = render(<MessageBubble sessionId={sessionId} message={message} />);
  const preview = view.container.querySelector(".tool-preview")?.textContent;
  expect(preview).toContain('"diff": "+native patch"');
  expect(preview).not.toContain('"path":');
  fireEvent.click(view.getByRole("button", { expanded: false }));
  expect(view.container.querySelector(".tool-detail")?.textContent).toBe(JSON.stringify(fileChangeResult, null, 2));
  expect(message.content).toBe(JSON.stringify(fileChange));
});

function versionedFileChange(): Message {
  const { native, ...attempt } = nativeRuntime(fileChange.item.id);
  return {
    seq: 5, role: "tool", type: "tool_result", tool_name: "fileChange",
    runtime_metadata: { ...attempt, tool_call_id: "call", record: {
      version: 1, source: { kind: "codex", ...native },
    } },
    content: JSON.stringify(fileChange),
  };
}

it("shows the diff for a versioned Codex file change only on the matching turn", () => {
  const message = versionedFileChange();
  const view = render(<MessageBubble sessionId="versioned-patch" message={message} />);
  expect(JSON.parse(view.container.querySelector(".tool-preview")!.textContent!)).toEqual({ diff: "+native patch" });
  fireEvent.click(view.getByRole("button", { expanded: false }));
  expect(view.container.querySelector(".tool-detail")?.textContent).toBe(JSON.stringify(fileChangeResult, null, 2));

  const other = JSON.stringify({ ...fileChange, turnId: "other" });
  view.rerender(<MessageBubble sessionId="versioned-patch" message={{ ...message, content: other }} />);
  expect(view.container.querySelector(".tool-detail")?.textContent).toBe(other);
});

it("uses the same preview in live and saved results when the original item ID is large", async () => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const sessionId = "long-item-id";
  const item = { ...fileChange.item, id: `patch-${"x".repeat(16 * 1024)}` };
  const output = JSON.stringify({ ...fileChange, item });
  const runtime_metadata = nativeRuntime(item.id);
  useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
  handleWsMessage({ type: "tool_result", session_id: sessionId, seq: 1, tool_use_id: item.id,
    runtime_metadata, native_item_type: "fileChange", output, is_error: false, body_state: "preview" });
  const live = useSessionStore.getState().messages[sessionId][0];
  const view = render(<MessageBubble sessionId={sessionId} message={live} />);
  const preview = view.container.querySelector(".tool-preview")!.textContent;
  expect(JSON.parse(preview!)).toEqual({ diff: "+native patch" });

  view.rerender(<MessageBubble sessionId="saved-long-item-id" message={{ ...live, tool_name: "fileChange" }} />);
  expect(view.container.querySelector(".tool-preview")!.textContent).toBe(preview);

  view.rerender(<MessageBubble sessionId={sessionId} message={{ ...live,
    content: JSON.stringify({ ...fileChange, turnId: "different-turn", item }),
  }} />);
  expect(view.container.querySelector(".tool-preview")!.textContent).toContain('"turnId":"different-turn"');
});

it("keeps the same collapsed diff preview regardless of path length", () => {
  const shortItem = { ...fileChange.item, changes: [{ ...fileChange.item.changes[0], path: "a.py" }] };
  const path = `/home/user/${'workspace"\\segment/'.repeat(6)}file.py`;
  const diff = "+native patch with a visible start".repeat(10);
  const longPathItem = { ...fileChange.item, changes: [{ ...fileChange.item.changes[0], path, diff }] };
  const shortDiffItem = { ...shortItem, changes: [{ ...shortItem.changes[0], diff }] };
  const shortView = render(<MessageBubble sessionId="short-path" message={{ role: "tool", type: "tool_result",
    runtime_metadata: nativeRuntime(shortDiffItem.id), tool_input: { native_item: shortDiffItem },
    content: JSON.stringify({ ...fileChange, item: shortDiffItem }),
  }} />);
  const shortPreview = shortView.container.querySelector(".tool-preview")!.textContent!;
  shortView.unmount();
  const view = render(<MessageBubble sessionId="long-patch" message={{ role: "tool", type: "tool_result",
    runtime_metadata: nativeRuntime(longPathItem.id), tool_input: { native_item: longPathItem },
    content: JSON.stringify({ ...fileChange, item: longPathItem }),
  }} />);
  const preview = view.container.querySelector(".tool-preview")!.textContent!;
  expect(preview).toBe(shortPreview);
  expect(preview.length).toBeLessThanOrEqual(120);
  const parsedPreview = JSON.parse(preview);
  expect(parsedPreview).toEqual({ diff: expect.stringMatching(/^\+native patch.+…$/) });
  expect("path" in parsedPreview).toBe(false);
  fireEvent.click(view.getByRole("button", { expanded: false }));
  const detailEntry = JSON.parse(view.container.querySelector(".tool-detail")!.textContent!).changes[0];
  expect(detailEntry).toEqual({ diff, kind: "update", move_path: "moved.py" });
  expect("path" in detailEntry).toBe(false);
});

it("preserves literal path fields inside diff content", () => {
  const diff = '+"path": "inside-diff.py"\n-old';
  const item = { ...fileChange.item, changes: [{ ...fileChange.item.changes[0], diff }] };
  const view = render(<MessageBubble sessionId="diff-with-path" message={{ role: "tool", type: "tool_result",
    runtime_metadata: nativeRuntime(item.id), tool_input: { native_item: item },
    content: JSON.stringify({ ...fileChange, item }),
  }} />);
  const preview = view.container.querySelector(".tool-preview")!.textContent!;
  expect(JSON.parse(preview)).toEqual({ diff });
  fireEvent.click(view.getByRole("button", { expanded: false }));
  const detail = JSON.parse(view.container.querySelector(".tool-detail")!.textContent!);
  expect(detail.changes[0]).toEqual({ diff, kind: "update", move_path: "moved.py" });
});

it("formats empty file change lists without failing", () => {
  const item = { ...fileChange.item, changes: [] };
  const view = render(<MessageBubble sessionId="empty-patch" message={{ role: "tool", type: "tool_result",
    runtime_metadata: nativeRuntime(item.id), tool_input: { native_item: item },
    content: JSON.stringify({ ...fileChange, item }),
  }} />);
  const expected = JSON.stringify({ changes: [], status: item.status }, null, 2);
  expect(view.container.querySelector(".tool-preview")!.textContent).toBe(expected);
  fireEvent.click(view.getByRole("button", { expanded: false }));
  expect(view.container.querySelector(".tool-detail")!.textContent).toBe(expected);
});

it("truncates non-BMP diffs on code-point boundaries within the preview budget", () => {
  const diff = "+" + "a".repeat(100) + "🚀".repeat(10);
  const item = { ...fileChange.item, changes: [{ ...fileChange.item.changes[0], diff }] };
  const view = render(<MessageBubble sessionId="emoji-patch" message={{ role: "tool", type: "tool_result",
    runtime_metadata: nativeRuntime(item.id), tool_input: { native_item: item },
    content: JSON.stringify({ ...fileChange, item }),
  }} />);
  const preview = view.container.querySelector(".tool-preview")!.textContent!;
  expect(preview.length).toBeLessThanOrEqual(120);
  const parsed = JSON.parse(preview);
  expect(parsed.diff.endsWith("…")).toBe(true);
  expect(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/.test(parsed.diff)).toBe(false);
});

it("falls back to raw content when a later file change entry is malformed", () => {
  const item = { ...fileChange.item, changes: [fileChange.item.changes[0], { path: "bad.py", kind: { type: "update" } }] };
  const content = JSON.stringify({ ...fileChange, item });
  const view = render(<MessageBubble sessionId="malformed-second" message={{ role: "tool", type: "tool_result",
    runtime_metadata: nativeRuntime(item.id), tool_input: { native_item: item }, content,
  }} />);
  expect(view.container.querySelector(".tool-preview")!.textContent).toBe(content.slice(0, 120));
  fireEvent.click(view.getByRole("button", { expanded: false }));
  expect(view.container.querySelector(".tool-detail")!.textContent).toBe(content);
});

it.each(["failed", "declined"])("shows %s from a saved file-change body with matching native identity", (status) => {
  const content = JSON.stringify({ ...fileChange, item: { ...fileChange.item, status } });
  const view = render(<MessageBubble sessionId="saved-patch" message={{ role: "tool", type: "tool_result",
    tool_name: "fileChange", content, is_error: true, runtime_metadata: nativeRuntime(fileChange.item.id) }} />);
  expect(view.getByText("Error")).toBeVisible();
  fireEvent.click(view.getByRole("button", { expanded: false }));
  expect(view.container.querySelector(".tool-detail")?.textContent).toBe(JSON.stringify({ ...fileChangeResult, status }, null, 2));
});

it.each([
  { tool_input: { native_item: { id: fileChange.item.id, type: "mcpToolCall" } }, runtime_metadata: nativeRuntime(fileChange.item.id) },
  { runtime_metadata: nativeRuntime(fileChange.item.id) },
  { tool_name: "fileChange", runtime_metadata: nativeRuntime("different-item") },
])("keeps the original result when its file-change JSON has no matching producer", (identity) => {
  const content = JSON.stringify(fileChange);
  const view = render(<MessageBubble sessionId="ordinary-result" message={{ role: "tool", type: "tool_result", content, ...identity }} />);
  fireEvent.click(view.getByRole("button", { expanded: false }));
  expect(view.container.querySelector(".tool-detail")?.textContent).toBe(content);
});

it.each(["completed", "failed", "declined"])("keeps the actual %s tool result without a native status caption", (status) => {
  const content = `Tool ${status}: actual output and reason`;
  const view = render(<MessageBubble sessionId="native-status" message={{
    role: "tool", type: "tool_result", content, is_error: status !== "completed",
    runtime_metadata: nativeRuntime("tool"), tool_input: { native_item: { id: "tool", type: "mcpToolCall", status } },
  }} />);
  expect(view.queryByText(status, { exact: true })).not.toBeInTheDocument();
  expect(view.getByText(status === "completed" ? "Result" : "Error")).toBeVisible();
  expect(view.getByText(content)).toBeVisible();
  fireEvent.click(view.container.querySelector<HTMLButtonElement>(".tool-header")!);
  expect(view.container.querySelector(".tool-detail")).toHaveTextContent(content);
});

it.each(["live", "history"])("shows a compact normal conclusion without completion details in %s", async (path) => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const { normalizeMessage } = await import("../lib/turnOutcome");
  const content = { kind: "outcome", operation: "message", request_id: "compact-result", status: "success",
    native_status: "completed", recovery: { transient: 2 }, recording_integrity: "complete" };
  useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
  handleWsMessage({ type: "result", session_id: "compact-result", terminal: true, seq: 1, content });
  const message = path === "live" ? useSessionStore.getState().messages["compact-result"][0] :
    normalizeMessage({ role: "system", type: "result", seq: 1, content });
  const view = render(<MessageBubble sessionId="compact-result" message={message} />);
  expect(view.getByText("Done")).toBeVisible();
  expect(view.queryByText("Completion details")).not.toBeInTheDocument();
  expect(view.container.querySelector("details")).toBeNull();
  expect(view.queryByText("Native: completed")).not.toBeInTheDocument();
  expect(view.queryByText("Model output was saved.")).not.toBeInTheDocument();
  expect(view.queryByText("2 recoveries")).not.toBeInTheDocument();
  expect(message.outcome).toMatchObject({ native_status: "completed", recovery: { transient: 2 } });
});

it("keeps literal output text without saved capture evidence in collapsed and expanded results", () => {
  const notice = "[输出已缩短：仅保存收到输出的头尾，中间未归档；以下不是完整日志。]";
  const content = notice + "\nHEAD\n" + "saved line\n".repeat(50) + "\n[... 中段已省略 ...]\nTAIL";
  const view = render(<MessageBubble sessionId="bounded-command" message={{ role: "tool", type: "tool_result",
    content, tool_use_id: "command", runtime_metadata: nativeRuntime("command"), tool_input: {
      native_item: { id: "command", type: "commandExecution", status: "completed", exitCode: 0 } } }} />);
  expect(view.container).toHaveTextContent(notice);
  fireEvent.click(view.container.querySelector<HTMLButtonElement>(".tool-header")!);
  expect(view.container).toHaveTextContent(notice);
  expect(view.container).toHaveTextContent("TAIL");
  expect(view.queryByRole("button", { name: "View full message" })).not.toBeInTheDocument();
});

it("shows a Bash command once without rendering native bookkeeping", () => {
  const command = "/bin/bash -lc 'cp source/trace.zip workspace/trace.zip'";
  const input = { command, native_item: { type: "commandExecution", id: "exec-original", command,
    cwd: "/working", status: "inProgress", processId: "123", exitCode: null,
    commandActions: [{ type: "unknown", command }] } };
  const view = render(<MessageBubble sessionId="bash-reader" message={{ role: "assistant", type: "tool_use",
    tool_name: "Bash", tool_input: input, runtime_metadata: nativeRuntime("exec-original") }} />);
  fireEvent.click(view.container.querySelector<HTMLButtonElement>(".tool-header")!);
  const detail = view.container.querySelector(".tool-detail")!;
  expect(detail.textContent).toBe(command);
  expect(detail).not.toHaveTextContent("native_item");
  expect(view.queryByText("Raw tool data", { exact: true })).not.toBeInTheDocument();
  expect(view.queryByLabelText("Raw tool input")).not.toBeInTheDocument();
  expect(view.container).not.toHaveTextContent("exec-original");
  expect(input.native_item.commandActions).toEqual([{ type: "unknown", command }]);
});

it("preserves structured Bash input when no canonical command is available", () => {
  const view = render(<MessageBubble sessionId="bash-reader" message={{ role: "assistant", type: "tool_use",
    tool_name: "Bash", tool_input: { unknown_argument: "original input" } }} />);
  fireEvent.click(view.container.querySelector<HTMLButtonElement>(".tool-header")!);
  expect(view.container.querySelector(".tool-detail")).toHaveTextContent('"unknown_argument": "original input"');
});

it("keeps real Bash options alongside the command", () => {
  const parameters = { command: "echo original", timeout: 5000, description: "Check the original file" };
  const view = render(<MessageBubble sessionId="tool-reader" message={{ role: "assistant", type: "tool_use",
    tool_name: "Bash", tool_input: parameters }} />);
  fireEvent.click(view.container.querySelector<HTMLButtonElement>(".tool-header")!);
  expect(view.container.querySelector(".tool-detail")!.textContent).toBe(JSON.stringify(parameters, null, 2));
});

it.each([
  { native_item: { type: "futureNativeTool", id: "native-id", meaningful_field: "Original business value", extension: null } },
  { threadId: "thread", turnId: "turn", item: { type: "fileChange", id: "native-id", changes: [{ path: "/original", diff: "+saved change" }] },
    unknown_sibling: { business: "Keep the original observation" } },
])("keeps native-only or unknown input readable when no separate arguments exist", (tool_input) => {
  const view = render(<MessageBubble sessionId="tool-reader" message={{ role: "assistant", type: "tool_use",
    tool_name: "nativeTool", tool_input, runtime_metadata: nativeRuntime("native-id") }} />);
  fireEvent.click(view.container.querySelector<HTMLButtonElement>(".tool-header")!);
  expect(view.container.querySelector(".tool-detail")!.textContent).toBe(JSON.stringify(tool_input, null, 2));
});

it.each(["Read", "mcp__wiki__read", "mcp__custom__lookup"])("separates %s native bookkeeping while retaining all business arguments", (tool_name) => {
  const parameters = { path: "/original", id: "business-id", nullable: null, options: { input: "real argument" },
    request_context: { request_id: "business-request", content: "Original business context" }, attempt_context: null };
  const input = { ...parameters, native_item: { type: "mcpToolCall", id: "native-audit-id", arguments: parameters, status: "completed" } };
  const view = render(<MessageBubble sessionId="tool-reader" message={{ role: "assistant", type: "tool_use", tool_name, tool_input: input,
    runtime_metadata: nativeRuntime("native-audit-id") }} />);
  fireEvent.click(view.container.querySelector<HTMLButtonElement>(".tool-header")!);
  expect(view.container.querySelector(".tool-detail")!.textContent).toBe(JSON.stringify(parameters, null, 2));
  expect(view.queryByText("Raw tool data", { exact: true })).not.toBeInTheDocument();
  expect(view.queryByLabelText("Raw tool input")).not.toBeInTheDocument();
  expect(input.native_item.arguments).toBe(parameters);
});

it.each([undefined, nativeRuntime("different-item")])("preserves envelope-like business arguments without matching native provenance", (runtime_metadata) => {
  const input = { id: "business-id", input: null, request_context: { caller: "business caller" }, attempt_context: { mode: "business" },
    native_item: { id: "business-item", type: "custom", value: "Actual argument" } };
  const view = render(<MessageBubble sessionId="tool-reader" message={{ role: "assistant", type: "tool_use",
    tool_name: "mcp__custom__lookup", tool_input: input, runtime_metadata }} />);
  fireEvent.click(view.container.querySelector<HTMLButtonElement>(".tool-header")!);
  expect(view.container.querySelector(".tool-detail")!.textContent).toBe(JSON.stringify(input, null, 2));
  expect(view.queryByText("Raw tool data", { exact: true })).not.toBeInTheDocument();
});

it("keeps an asynchronous question visible when its saved body needs expansion", () => {
  const view = render(<MessageBubble sessionId="question-preview" message={{ role: "assistant", type: "text", seq: 4,
    content: "Question body preview…", body_state: "preview", detail_ref: "/api/sessions/question-preview/messages/4",
    tool_input: { async_questions_preview: true } }} />);
  expect(view.getByRole("region", { name: "Question for you" })).toBeVisible();
  expect(view.getByRole("button", { name: "View full message" })).toBeVisible();
});

describe("saved message previews", () => {
  afterEach(() => vi.unstubAllGlobals());
  const preview = { role: "assistant" as const, type: "text", seq: 7, content: "Saved preview…",
    body_state: "preview" as const, detail_ref: "/api/sessions/original/messages/7" };

  it.each(["saved", "degraded"])("only replaces a %s AGY root preview with its complete original row while still viewing the session", async kind => {
    useSessionStore.setState({ token: "reader", activeSessionId: "original", mainView: "chat" });
    const attempt = { request_id: "request", attempt_id: "attempt" };
    const row: Message = { ...preview, content: "中……", tool_input: { root_block_seq: 3 },
      runtime_metadata: { ...attempt, record: { version: 1, text_purpose: "progress", source: {
        kind: "acp", session_id: "root", root_session_id: "root", input_group_id: "1",
      } } }, root_text: { ...attempt, block_seq: 3, start: 0, end: 10, prefix_bytes: 6, truncated: true } };
    const full = { role: "assistant", type: "text", seq: 7, content: "中…🎋", tool_input: row.tool_input,
      runtime_metadata: row.runtime_metadata };
    const late = deferred<Response>();
    const fetch = vi.fn().mockResolvedValueOnce(Response.json({ ...full, tool_input: { root_block_seq: 2 } }))
      .mockResolvedValueOnce(Response.json({ ...full, content: "中…" }))
      .mockResolvedValueOnce(Response.json({ ...full, content: "错…🎋" }))
      .mockResolvedValueOnce(Response.json({ ...full, session_id: "other" }))
      .mockReturnValueOnce(late.promise).mockResolvedValueOnce(Response.json(full));
    vi.stubGlobal("fetch", fetch);
    const shown = kind === "degraded" ? { ...row, type: "notice", identity_unavailable: true,
      runtime_metadata: undefined, tool_input: undefined } : row;
    const view = render(<MessageBubble sessionId="original" message={shown} />);
    const open = () => fireEvent.click(view.getByRole("button", { name: "View full message" }));
    for (let i = 0; i < 4; i++) {
      open();
      expect(await view.findByRole("alert")).toHaveTextContent(/does not match/);
      expect(view.getByText("中……")).toBeVisible();
    }
    open();
    act(() => useSessionStore.getState().setActiveSessionId("other"));
    await act(async () => late.resolve(Response.json(full)));
    expect(view.queryByText(full.content)).toBeNull();
    act(() => useSessionStore.getState().setActiveSessionId("original"));
    open();
    expect(await view.findByText(full.content)).toBeVisible();
    view.rerender(<MessageBubble sessionId="original" message={{ ...shown, content: "中…",
      root_text: { ...row.root_text!, prefix_bytes: 3 } }} />);
    expect(view.getByText(full.content)).toBeVisible();
    expect(fetch.mock.calls.map(([path]) => path)).toEqual(Array(6).fill(preview.detail_ref + "?view=browser"));
  });

  it("loads only on expansion, retains preview on failure and retries the full GET", async () => {
    useSessionStore.setState({ token: "preview-token" });
    const fetcher = vi.fn().mockResolvedValueOnce(new Response("missing", { status: 503 }))
      .mockResolvedValueOnce(Response.json({ role: "assistant", type: "text", seq: 7, content: "Complete original answer" }));
    vi.stubGlobal("fetch", fetcher);
    const view = render(<MessageBubble sessionId="original" message={preview} />);
    expect(fetcher).not.toHaveBeenCalled();
    fireEvent.click(view.getByRole("button", { name: "View full message" }));
    await waitFor(() => expect(view.getByRole("alert")).toHaveTextContent("503"));
    expect(view.getByText("Saved preview…")).toBeVisible();
    fireEvent.click(view.getByRole("button", { name: "Retry full message" }));
    await waitFor(() => expect(view.getByText("Complete original answer")).toBeVisible());
    expect(view.getByRole("button", { name: "Show preview" })).toBeVisible();
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual([`${preview.detail_ref}?view=browser`, `${preview.detail_ref}?view=browser`]);
  });

  it.each(["tool_use", "tool_result"])("loads a %s through its existing expansion without preview notices", async (type) => {
    useSessionStore.setState({ token: "tool-reader" });
    const tool = { ...preview, type, tool_name: "Read", tool_input: { file_path: "/original" }, content: "Short result" };
    const fetcher = vi.fn().mockResolvedValue(Response.json({ ...tool, content: "Complete result", tool_input: { file_path: "/original", complete: true } }));
    vi.stubGlobal("fetch", fetcher);
    const view = render(<MessageBubble sessionId="original" message={tool} />);
    expect(view.queryByText("Preview · some content is not shown")).not.toBeInTheDocument();
    expect(view.queryByRole("button", { name: "View full message" })).not.toBeInTheDocument();
    expect(fetcher).not.toHaveBeenCalled();
    fireEvent.click(view.container.querySelector<HTMLButtonElement>(".tool-header")!);
    await waitFor(() => expect(view.getByText(type === "tool_use" ? /"complete": true/ : "Complete result")).toBeVisible());
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual([`${preview.detail_ref}?view=browser`]);
    fireEvent.click(view.container.querySelector<HTMLButtonElement>(".tool-header")!);
    fireEvent.click(view.container.querySelector<HTMLButtonElement>(".tool-header")!);
    expect(fetcher).toHaveBeenCalledTimes(1);
  });

  it("formats a versioned Codex file change after fetching its full body on expansion", async () => {
    useSessionStore.setState({ token: "tool-reader", activeSessionId: "original", mainView: "chat" });
    const item = { ...fileChange.item, changes: [{ ...fileChange.item.changes[0], path: "x".repeat(25000) }] };
    const full = { ...versionedFileChange(), seq: preview.seq, content: JSON.stringify({ ...fileChange, item }) };
    const row = { ...preview, ...full, content: full.content.slice(0, 120) };
    const fetcher = vi.fn().mockResolvedValue(Response.json(full));
    vi.stubGlobal("fetch", fetcher);
    const view = render(<MessageBubble sessionId="original" message={row} />);
    expect(view.container.querySelector(".tool-preview")?.textContent).toBe(row.content);
    expect(fetcher).not.toHaveBeenCalled();
    fireEvent.click(view.getByRole("button", { expanded: false }));
    await waitFor(() => expect(view.container.querySelector(".tool-detail")?.textContent).toBe(
      JSON.stringify({ changes: [fileChangeResult.changes[0]], status: "completed" }, null, 2)));
    fireEvent.click(view.getByRole("button", { expanded: true }));
    expect(JSON.parse(view.container.querySelector(".tool-preview")!.textContent!)).toEqual({ diff: "+native patch" });
    expect(fetcher.mock.calls.map(([url]) => url)).toEqual([`${preview.detail_ref}?view=browser`]);
  });

  it("renders the complete saved card record after expansion without replacing live card state", async () => {
    const card = { role: "system" as const, type: "native_subagent", seq: 7, body_state: "preview" as const,
      detail_ref: "/api/sessions/original/messages/7", tool_input: { card_id: "card", task_id: "task", status: "failed", name: "Preview helper" } };
    useSessionStore.setState({ token: "card-token", messages: { original: [card] }, subagents: {} });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({ role: "system", type: "native_subagent", seq: 7,
      runtime_metadata: { request_id: "complete-saved-request", attempt_id: "complete-saved-attempt" },
      tool_input: { ...card.tool_input, name: "Complete saved helper name", description: "Complete saved card description", steps: ["Complete saved step"] } })));
    const view = render(<MessageBubble sessionId="original" message={card} />);
    fireEvent.click(view.getByRole("button", { name: "View full message" }));
    await waitFor(() => expect(view.getByText(/Complete saved card description/)).toBeVisible());
    expect(view.getByText(/Complete saved step/)).toBeVisible();
    expect(view.getByText(/complete-saved-request/)).toBeVisible();
    expect(useSessionStore.getState().messages.original[0].tool_input?.name).toBe("Preview helper");
  });

  it("exposes original identity fields when an unavailable association is read in full", async () => {
    useSessionStore.setState({ token: "identity-reader" });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({ role: "assistant", type: "question_request", seq: 7,
      runtime_metadata: { request_id: "original-request", attempt_id: "original-attempt", native: {
        thread_id: "Original native identity", turn_id: "turn", root_thread_id: "root", root_turn_id: "turn" } },
      tool_input: { questions: [{ question: "Original question", options: [{ label: "Original saved option" }] }] } })));
    const view = render(<MessageBubble sessionId="original" message={{ ...preview, type: "notice",
      content: "Original associations are unavailable in this preview.", identity_unavailable: true }} />);
    fireEvent.click(view.getByRole("button", { name: "View full message" }));
    await waitFor(() => expect(view.getByText(/Original native identity/)).toBeVisible());
    expect(view.getByText(/Original saved option/)).toBeVisible();
    expect(view.queryByRole("button", { name: "Submit" })).not.toBeInTheDocument();
  });

  it.each(["message", "account", "window"])("does not publish an unfinished or retired read across %s changes", async (boundary) => {
    useSessionStore.setState({ token: "preview-token" });
    let finish!: (value: unknown) => void;
    const body = new Promise((resolve) => { finish = resolve; });
    const fetcher = vi.fn().mockResolvedValue({ ok: true, json: () => body });
    vi.stubGlobal("fetch", fetcher);
    const view = render(<MessageBubble sessionId="original" message={preview} />);
    fireEvent.click(view.getByRole("button", { name: "View full message" }));
    await waitFor(() => expect(view.getByText("Loading full message…")).toBeVisible());
    expect(view.queryByText("Full message")).not.toBeInTheDocument();
    if (boundary === "message") view.rerender(<MessageBubble sessionId="next" message={{ ...preview, seq: 8, content: "Next preview…",
      detail_ref: "/api/sessions/next/messages/8" }} />);
    else act(() => {
      if (boundary === "account") useSessionStore.setState({ accountGeneration: useSessionStore.getState().accountGeneration + 1 });
      else useSessionStore.getState().setMessages("original", []);
    });
    expect(fetcher.mock.calls[0][1].signal.aborted).toBe(true);
    finish({ role: "assistant", type: "text", seq: 7, content: "Retired original answer" });
    await waitFor(() => expect(view.getByText(boundary === "message" ? "Next preview…" : "Saved preview…")).toBeVisible());
    expect(view.queryByText("Retired original answer")).not.toBeInTheDocument();
  });
});

it.each(["live", "history"].flatMap<{
  path: string; status: string; effect: string | undefined; confirmed?: boolean; label: string;
}>((path) => [
  { path, status: "success", effect: "applied", label: "Context compacted" },
  { path, status: "success", effect: "not_applied", label: "No compaction needed" },
  { path, status: "success", effect: "unknown", confirmed: true, label: "Compaction command completed. Effect not reported." },
  { path, status: "success", effect: "unknown", confirmed: false, label: "Compaction effect unknown" },
  { path, status: "success", effect: "unknown", label: "Compaction effect unknown" },
  { path, status: "success", effect: undefined, label: "Compaction effect unknown" },
  { path, status: "failed", effect: "unknown", label: "Compaction failed" },
  { path, status: "interrupted", effect: "unknown", label: "Compaction interrupted" },
]))("renders $status with effect=$effect and confirmation=$confirmed in $path records", async ({ path, status, effect, confirmed, label }) => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const { normalizeMessage } = await import("../lib/turnOutcome");
  const compact = effect ? { effect, command_completed: confirmed,
    command_source: confirmed ? "fixture" : undefined } : undefined;
  const content = { kind: "outcome", operation: "compact", request_id: "compact-result", status,
    recovery: {}, compact };
  const failed = status !== "success";
  let message = normalizeMessage({ role: "system", type: "result", seq: 2, is_error: failed, content });
  if (path === "live") {
    useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
    handleWsMessage({ type: "result", session_id: "compact", seq: 2, terminal: true, is_error: failed, content });
    message = useSessionStore.getState().messages.compact[0];
  }
  const view = render(<MessageBubble sessionId="compact" message={message} />);
  expect(view.getByText(label)).toBeVisible();
  if (effect !== "applied") expect(view.queryByText("Context compacted")).not.toBeInTheDocument();
});

it.each(["live", "history"])("keeps compact effect separate from an interrupted business outcome in %s records", async (path) => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const { normalizeMessage } = await import("../lib/turnOutcome");
  const content = { kind: "outcome", operation: "compact", request_id: "compact-original", status: "interrupted",
    recovery: {}, compact: { effect: "applied", item_ids: ["native-compact-item"] }, final_answer: null };
  useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
  handleWsMessage({ type: "result", session_id: "compact", seq: 2, terminal: true, is_error: true, content });
  const message = path === "live" ? useSessionStore.getState().messages.compact[0] :
    normalizeMessage({ role: "system", type: "result", seq: 2, is_error: true, content });
  const view = render(<MessageBubble sessionId="compact" message={message} />);
  expect(view.getByText("Compaction interrupted")).toBeVisible();
  expect(view.getByText("Native history was compacted. Chat messages are preserved.")).toBeVisible();
  expect(view.queryByText("Model output was saved.")).not.toBeInTheDocument();
});

it.each(["complete", "incomplete"])("presents an unconfirmed compact return with %s records", async (integrity) => {
  const { normalizeMessage } = await import("../lib/turnOutcome");
  const msg = normalizeMessage({
    role: "system", type: "result", seq: 3, is_error: true,
    content: { kind: "outcome", operation: "compact", status: "failed", code: "compact_unconfirmed",
      request_id: "compact-original", native_status: "completed", recording_integrity: integrity,
      compact: { effect: "unknown", request_returned: true } },
  });
  const view = render(<MessageBubble sessionId="compact" message={msg} />);
  if (integrity === "complete") {
    const result = view.getByText("Compaction request returned. Effect unconfirmed.");
    expect(result).not.toHaveClass("text-destructive");
  } else {
    expect(view.getByText("Compaction failed")).toHaveClass("text-destructive");
  }
});

it.each(["live", "history"].flatMap((path) => [
  { path, status: "success", supplement: "adopted", label: "已纳入后续批次范围" },
  { path, status: "success", supplement: "not_applied", label: "补充未纳入" },
  { path, status: "interrupted", supplement: "not_applied", label: "补充未纳入" },
  { path, status: "failed", supplement: "adopted", label: null },
  { path, status: "success", supplement: undefined, label: null },
]))("uses the committed supplement result for $status $path messages", async ({ path, status, supplement, label }) => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const { normalizeMessage } = await import("../lib/turnOutcome");
  const content = { kind: "outcome", operation: "message", request_id: "supplement", status, ticket_supplement: supplement };
  useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
  handleWsMessage({ type: "result", session_id: "ticket", seq: 2, terminal: true, content });
  const message = path === "live" ? useSessionStore.getState().messages.ticket[0] :
    normalizeMessage({ role: "system", type: "result", seq: 2, content });
  const view = render(<MessageBubble sessionId="ticket" message={message} />);
  if (label) expect(view.getByText(label)).toBeVisible();
  if (label !== "已纳入后续批次范围") expect(view.queryByText("已纳入后续批次范围")).toBeNull();
  if (label !== "补充未纳入") expect(view.queryByText("补充未纳入")).toBeNull();
});

it.each(["live", "history"])("keeps native compact diagnostics in %s records without a completion details container", async (path) => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const { normalizeMessage } = await import("../lib/turnOutcome");
  const content = { kind: "outcome", operation: "compact", request_id: "compact-command", status: "failed", recovery: {},
    message: "Error: No messages to compact", compact: { effect: "unknown", item_ids: [], native_command: {
      input_uuid: "original-native-input", local_command_run: { command: "compact", args: "" },
      local_command_outcome: { kind: "failed" },
    } } };
  useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
  handleWsMessage({ type: "result", session_id: "native-command", seq: 1, terminal: true, is_error: true, content });
  const message = path === "live" ? useSessionStore.getState().messages["native-command"][0] :
    normalizeMessage({ role: "system", type: "result", seq: 1, is_error: true, content });
  const view = render(<MessageBubble sessionId="native-command" message={message} />);
  expect(view.getByText(/Error: No messages to compact/)).toBeVisible();
  expect(view.queryByText("Completion details")).not.toBeInTheDocument();
  expect(view.queryByLabelText("Native command details")).not.toBeInTheDocument();
  expect(message.outcome?.compact?.native_command).toEqual(content.compact.native_command);
});

it.each([
  ["live", "failed", "unknown", "local"], ["history", "failed", "unknown", "local"],
  ["live", "interrupted", "unknown", "local"], ["history", "interrupted", "unknown", "local"],
  ["live", "failed", "applied", "local"], ["history", "failed", "applied", "local"],
  ["live", "interrupted", "applied", "local"], ["history", "interrupted", "applied", "local"],
  ["live", "failed", "unknown", "terminal-errors"], ["history", "failed", "unknown", "terminal-errors"],
  ["live", "failed", "applied", "terminal-errors"], ["history", "failed", "applied", "terminal-errors"],
])("shows the native compact reason in %s %s results with %s effects from %s", async (path, status, effect, source) => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const { normalizeMessage } = await import("../lib/turnOutcome");
  const content = { kind: "outcome", operation: "compact", request_id: "lost-terminal", status, recovery: {},
    message: status === "interrupted" ? "Stopped by user" : "Backend ended without a terminal result",
    compact: { effect, reason: source === "terminal-errors"
      ? "Native hook refused compaction\nNative command cannot continue" : "Native hook refused compaction", item_ids: [],
    native_command: source === "terminal-errors" ? undefined : {
      input_uuid: "original-native-input", local_command_outcome: { kind: "failed" },
    } } };
  useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
  handleWsMessage({ type: "result", session_id: "lost-terminal", seq: 1, terminal: true, is_error: true, content });
  const message = path === "live" ? useSessionStore.getState().messages["lost-terminal"][0] :
    normalizeMessage({ role: "system", type: "result", seq: 1, is_error: true, content });
  const view = render(<MessageBubble sessionId="lost-terminal" message={message} />);
  expect(view.getByText(/Native hook refused compaction/)).toBeVisible();
  if (source === "terminal-errors") expect(view.getByText(/Native command cannot continue/)).toBeVisible();
  expect(view.getByText(effect === "applied" ? /Native history was compacted/ : /Native history changes could not be confirmed/)).toBeVisible();
});

it("uses a neutral explanation for an unknown historical question closure", () => {
  const view = render(<MessageBubble sessionId="legacy-question" message={{ role: "system", type: "question_closed",
    content: "Legacy transport detail", tool_input: { reason: "unknown_legacy_reason" } }} />);
  expect(view.getByText("The original question is closed.")).toBeVisible();
  expect(view.getByText("Legacy transport detail")).not.toBeVisible();
  fireEvent.click(view.getByText("Original closure details"));
  expect(view.getByText("Legacy transport detail")).toBeVisible();
});

it.each(["live", "history"])("shows one canonical primary cause and retains diagnostic evidence in %s records", async (path) => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const { normalizeMessage } = await import("../lib/turnOutcome");
  const cause = "The model turn completed, but required tool results were not confirmed.";
  const content = { kind: "outcome", operation: "message", request_id: "primary", status: "failed", message: cause,
    native_status: "completed", recovery: {}, recording_integrity: "incomplete",
    recording_issues: { native_collection_incomplete: 1 }, recording_locations: [{ kind: "native_collection_incomplete", line: 7 }],
    final_answer: { thread_id: "root", turn_id: "turn", message_seqs: [1] } };
  const tool_input = { attempt_context: { request_id: "primary", attempt_id: "attempt" } };
  useSessionStore.setState({ messages: { primary: [{ role: "assistant", type: "text", seq: 1, content: "Saved final", runtime_metadata: {
    request_id: "primary", attempt_id: "attempt", native: { thread_id: "root", turn_id: "turn", root_thread_id: "root", root_turn_id: "turn",
      item_id: "final", phase: "final_answer" },
  } }] }, lastAppliedSeq: {} });
  handleWsMessage({ type: "result", session_id: "primary", seq: 2, terminal: true, is_error: true, content, tool_input });
  const message = path === "live" ? useSessionStore.getState().messages.primary[1] :
    normalizeMessage({ role: "system", type: "result", seq: 2, is_error: true, content, tool_input });
  expect(message.outcome?.recording_locations).toEqual(content.recording_locations);
  const view = render(<MessageBubble sessionId="primary" message={message} />);
  expect(view.getAllByText(cause)).toHaveLength(1);
  expect(view.getByText(cause)).toBeVisible();
  expect(view.queryByText("The answer was saved; completion records are incomplete.")).not.toBeInTheDocument();
  expect(view.queryByText("Native: completed")).not.toBeInTheDocument();
  expect(view.queryByText("Completion details")).not.toBeInTheDocument();
  expect(view.queryByText("Model output was saved.")).not.toBeInTheDocument();
  expect(view.queryByText("Completion records are incomplete.")).not.toBeInTheDocument();
  expect(message.outcome).toMatchObject({ native_status: "completed", final_answer: content.final_answer,
    recording_issues: content.recording_issues });
  expect(view.queryByText("Done")).not.toBeInTheDocument();
});

it.each(["live", "history"])("shows the missing-final explanation directly and keeps native status in %s records", async (path) => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const { normalizeMessage } = await import("../lib/turnOutcome");
  const content = { kind: "outcome", operation: "message", request_id: "r", status: "failed", recovery: {}, native_status: "completed",
    recording_integrity: "incomplete", recording_issues: { native_final_missing: 1 },
    final_answer: { thread_id: "root", turn_id: "turn", message_seqs: [1] } };
  useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
  handleWsMessage({ type: "result", session_id: "integrity", terminal: true, seq: 2, content });
  const message = path === "live" ? useSessionStore.getState().messages.integrity[0] :
    normalizeMessage({ type: "result", role: "system", content });
  expect(message.outcome).toMatchObject({ native_status: "completed", recording_integrity: "incomplete",
    recording_issues: { native_final_missing: 1 } });
  const view = render(<MessageBubble sessionId="integrity" message={message} />);
  expect(view.queryByText("Native: completed")).not.toBeInTheDocument();
  expect(view.getByText("The model turn completed, but declared final output was not confirmed in the saved transcript.")).toBeVisible();
  expect(view.queryByText("Completion details")).not.toBeInTheDocument();
});

it.each([["live", "idle", "Idle timeout"], ["history", "overall", "Turn time limit reached"]])(
  "shows the watchdog cause and keeps its evidence in %s", async (path, reason, label) => {
    const { handleWsMessage } = await import("../hooks/useWebSocket");
    const { normalizeMessage } = await import("../lib/turnOutcome");
    const watchdog = { reason, limit_seconds: 1800, idle_policy_source: "profile", retirement: "proven",
      cancel_requested: true, native_cancel_observed: false };
    const content = { kind: "outcome", operation: "message", request_id: "watchdog", status: "failed",
      code: "turn_timeout", recording_integrity: "incomplete", watchdog,
      activity: { attempt_id: "original", idle_limit_seconds: 1800, idle_policy_source: "profile",
        warning_seconds: 300, overall_limit_seconds: 1800, coverage: "root_and_child", unconfirmed_calls: null,
        last_activity_scope: "child", last_activity_at: "2026-12-15T12:30:00Z" } };
    useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
    handleWsMessage({ type: "result", session_id: "watchdog", terminal: true, seq: 1, content,
      request_id: content.request_id, attempt_id: content.activity.attempt_id });
    const message = path === "live" ? useSessionStore.getState().messages.watchdog[0] :
      normalizeMessage({ role: "system", type: "result", content });
    expect(message.outcome?.watchdog).toEqual(watchdog);
    const view = render(<MessageBubble sessionId="watchdog" message={message} />);
    expect(view.getByText(label)).toBeVisible();
    expect(view.getByText(/Last child activity/)).toHaveTextContent("Root and child activity observed");
    expect(view.getByText("Completion records are incomplete.")).toBeVisible();
  },
);

it.each(["live", "history"])("keeps the only incomplete-recording explanation in the %s primary result", async (path) => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const { normalizeMessage } = await import("../lib/turnOutcome");
  const content = { kind: "outcome", operation: "message", request_id: "gap", status: "failed", recovery: {},
    recording_integrity: "incomplete", recording_issues: { protocol_gap: 1 } };
  useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
  handleWsMessage({ type: "result", session_id: "gap", seq: 1, content });
  const message = path === "live" ? useSessionStore.getState().messages.gap[0] :
    normalizeMessage({ role: "system", type: "result", content });
  const view = render(<MessageBubble sessionId="gap" message={message} />);
  expect(view.getByText("Completion records are incomplete.")).toBeVisible();
  expect(view.queryByText(/available below/)).not.toBeInTheDocument();
});

it.each(["live", "history"])("keeps a recording gap distinct from an execution failure in %s", async (path) => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const { normalizeMessage } = await import("../lib/turnOutcome");
  const content = { kind: "outcome", operation: "message", request_id: "failed-gap", status: "failed",
    native_status: "failed", message: "execution failed", recovery: {},
    recording_integrity: "incomplete", recording_issues: { invalid_json: 1 } };
  useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
  handleWsMessage({ type: "result", session_id: "failed-gap", seq: 1, content });
  const message = path === "live" ? useSessionStore.getState().messages["failed-gap"][0] :
    normalizeMessage({ role: "system", type: "result", content });
  const view = render(<MessageBubble sessionId="failed-gap" message={message} />);
  expect(view.getByText(/execution failed/)).toBeVisible();
  expect(view.getByText(/Completion records are incomplete\./)).toBeVisible();
  expect(view.queryByText("Completion details")).not.toBeInTheDocument();
  expect(message.outcome?.recording_issues).toEqual({ invalid_json: 1 });
});

it.each([["expired", "system", "System · expired"], ["answered", "agent", "Agent"],
  ["answered", "account", "You"], ["answered", "unknown", "Answer · source unknown"]])(
  "labels %s answers from %s", (disposition, kind, label) => {
    const { getByText, queryByText } = render(<MessageBubble sessionId="question-source" message={{
      type: "question_answer", role: "user", content: "Answer content",
      tool_input: { question_resolution: { disposition, source: { kind } } },
    }} />);
    expect(getByText(label)).toBeTruthy();
    if (kind !== "account") expect(queryByText("You")).toBeNull();
  },
);

it("offers a native image's original path through live WS and saved history", async () => {
  const { handleWsMessage } = await import("../hooks/useWebSocket");
  const savedPath = "/original/native-image.png";
  const metadata = { request_id: "r", attempt_id: "a", native: { thread_id: "root", turn_id: "turn",
    root_thread_id: "root", root_turn_id: "turn", item_id: "image" } };
  useSessionStore.setState({ messages: {}, lastAppliedSeq: {} });
  handleWsMessage({ type: "tool_result", session_id: "image-session", seq: 1, tool_use_id: "image",
    output: `Generated image saved at: ${savedPath}`, is_error: false, runtime_metadata: metadata,
    tool_input: { native_item: { id: "image", type: "imageGeneration", status: "completed", savedPath } } });
  const message = useSessionStore.getState().messages["image-session"][0];
  expect(message.tool_input?.native_item).toMatchObject({ savedPath });
  const writeText = vi.fn().mockResolvedValue(undefined);
  const descriptor = Object.getOwnPropertyDescriptor(navigator, "clipboard");
  Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
  try {
    const rendered = render(<MessageBubble sessionId="image-session" message={message} />);
    fireEvent.click(rendered.getByRole("button", { name: "Copy path" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(savedPath));
    fireEvent.click(rendered.getByRole("button", { name: "Open in viewer" }));
    expect(useSessionStore.getState().viewer).toMatchObject({ sessionId: "image-session", path: savedPath });
    rendered.unmount();
    const restored = render(<MessageBubble sessionId="image-session" message={JSON.parse(JSON.stringify(message))} />);
    expect(restored.getByRole("button", { name: "Copy path" })).toBeVisible();
  } finally {
    if (descriptor) Object.defineProperty(navigator, "clipboard", descriptor);
    else Reflect.deleteProperty(navigator, "clipboard");
  }
});

it("shows hook provenance as a collapsed tool observation", () => {
  const { getByRole, queryByText, getByText } = render(<MessageBubble sessionId="hook" message={{
    role: "tool", type: "tool_result", content: "Hook context from hook-1", tool_input: {
      native_item: { type: "hookPrompt", fragments: [{ text: "Hook context", hookRunId: "hook-1" }] },
    }, runtime_metadata: { request_id: "r", attempt_id: "a", native: {
      thread_id: "root", turn_id: "turn", root_thread_id: "root", root_turn_id: "turn" } },
  }} />);
  expect(queryByText("You")).toBeNull();
  fireEvent.click(getByRole("button", { name: /Hook prompt/ }));
  expect(getByText("Hook context from hook-1")).toBeVisible();
});

it.each(["old-tool", undefined])("keeps historical tool approvals readable without actions (id: %s)", (toolUseId) => {
  const { getByText, queryByRole } = render(<MessageBubble sessionId="approval-history" message={{
    role: "tool", type: "tool_approval_request", tool_name: "Write", tool_use_id: toolUseId,
    tool_input: { file_path: "/tmp/notes.txt", content: "Historical content" },
  }} />);
  expect(getByText("Write")).toBeTruthy();
  expect(getByText(/Historical tool approval request/)).toBeTruthy();
  expect(getByText(/Historical content/)).toHaveTextContent('"file_path": "/tmp/notes.txt"');
  expect(queryByRole("button")).toBeNull();
});

it("renders a persisted material-only delivery notice after history reload", () => {
  const content = "Task result retained; no automatic reply was started.";
  const { getByText } = render(<MessageBubble sessionId="retained" message={{
    role: "system", type: "delivery_notice", content,
  }} />);
  expect(getByText(content)).toBeTruthy();
});

it("keeps a native follow-up card separate from the same helper's earlier result", () => {
  const sessionId = "native-follow-up";
  const scope = { request_id: "request", attempt_id: "attempt" };
  const spawn = { ...scope, tool_call_id: "spawn-call" };
  const followUp = { ...scope, tool_call_id: "follow-up-call" };
  useSessionStore.getState().setSubagents(sessionId, [
    {
      task_id: "child-thread", tool_call_id: "spawn-call", tool_use_id: "raw-spawn",
      runtime_metadata: spawn,
      status: "completed", name: "Auditor", description: "Review complete",
      prompt: "First review", summary: "Earlier verified answer", steps: [],
    },
    {
      task_id: "child-thread", tool_call_id: "follow-up-call", tool_use_id: "native-follow-up",
      runtime_metadata: followUp,
      status: "interrupted", stop_reason: "parent_done", name: "Auditor",
      description: "Reviewing changed file", prompt: "Review the change", summary: "", steps: [],
    },
  ]);
  const openings: Message[] = [
    {
      role: "assistant", type: "tool_use", tool_name: "subagent:spawn_agent", tool_use_id: "raw-spawn",
      tool_input: { prompt: "First review" },
      runtime_metadata: spawn,
    },
    {
      role: "assistant", type: "tool_use", tool_name: "subagent:followup_task", tool_use_id: "native-follow-up",
      tool_input: { native_thread_id: "child-thread", agent_path: "auditor" },
      runtime_metadata: followUp,
    },
  ];
  const rows = nativeChatMessages(openings, Object.values(useSessionStore.getState().subagents[sessionId]));
  const { getByText, queryByText, getByRole, container } = render(<>{rows.map((row) =>
    <MessageBubble key={row.runtime_metadata?.tool_call_id} sessionId={sessionId} message={row} />)}</>);
  expect(getByText("Continue task · subagent:followup_task")).toBeVisible();
  const previous = getByRole("button", { name: /Completed · No confirmed answer yet/ });
  const follow = getByRole("button", { name: /Interrupted/ });
  expect(queryByText("Earlier verified answer")).toBeNull();
  fireEvent.click(follow);
  expect(queryByText("Earlier verified answer")).toBeNull();
  fireEvent.click(previous);
  expect(getByText("Observed output").closest(".subagent-card")).toContainElement(getByText("Earlier verified answer"));
  expect(follow.closest(".subagent-card")).not.toHaveTextContent("Earlier verified answer");
  expect(getByText("Parent turn ended before completion")).toBeTruthy();
  expect(container.querySelectorAll(".subagent-card")).toHaveLength(2);
});

it("renders a failed result with its cause instead of Done", () => {
  const { getByText, queryByText } = render(
    <MessageBubble sessionId="s1" message={{
      role: "system", type: "result", is_error: true,
      content: "Selected model is at capacity",
    }} />
  );
  expect(getByText("Failed")).toBeTruthy();
  expect(getByText("Selected model is at capacity")).toBeTruthy();
  expect(queryByText(/Done/)).toBeNull();
});

it.each([
  ["success", "Done"], ["interrupted", "Interrupted"], ["unknown", "Ended · outcome not recorded"],
])("shows %s outcomes honestly after loading history", (status, label) => {
  useSessionStore.getState().setMessages("result-display", [{
    role: "system", type: "result",
    content: status === "unknown" ? null : {
      kind: "outcome", operation: "message", status, request_id: "r1", recovery: { transient: 1 },
      message: status === "interrupted" ? "(interrupted by user)" : null,
    },
  }]);
  const { getByText, queryByText } = render(<MessageBubble sessionId="result-display"
    message={useSessionStore.getState().messages["result-display"][0]} />);
  expect(getByText(label)).toBeTruthy();
  expect(queryByText("1 recovery")).toBeNull();
  if (status !== "unknown") expect(useSessionStore.getState().messages["result-display"][0].outcome?.recovery).toEqual({ transient: 1 });
  if (status !== "success") expect(queryByText(/^Done/)).toBeNull();
});

it("keeps recovery details expandable while showing its attempt count", () => {
  useSessionStore.getState().setMessages("recovery-display", [{
    role: "system", type: "recovery", content: {
      kind: "recovery", phase: "retrying", code: "transient_retry",
      message: "Provider temporarily unavailable", attempt: 1, maximum: 2,
    },
  }]);
  const { container, getByText } = render(<MessageBubble sessionId="recovery-display"
    message={useSessionStore.getState().messages["recovery-display"][0]} />);
  expect(getByText("Recovering · attempt 1/2")).toBeTruthy();
  expect(getByText("Provider temporarily unavailable")).toBeTruthy();
  expect(container.querySelector("details")?.hasAttribute("open")).toBe(false);
});

it("shows a saved resume restriction and offers a new conversation in the directory", () => {
  const start = vi.fn();
  const message = "Octopus HTTP MCP tools are restricted for this resumed conversation. An earlier input is unconfirmed.";
  useSessionStore.getState().setMessages("restricted", [{
    role: "system", type: "recovery", content: {
      kind: "recovery", phase: "diagnostic", code: "resume_tools_restricted", message,
      request_id: "new-request", risk: "input_unconfirmed",
      blocking_request_id: "earlier-request", blocking_attempt_id: "earlier-attempt",
      missing_evidence: ["input_delivery"], read_budget_exceeded: false,
    },
  }]);
  const { getByRole } = render(<MessageBubble sessionId="restricted" onStartNewConversation={start}
    message={useSessionStore.getState().messages.restricted[0]} />);
  expect(getByRole("status")).toHaveTextContent(message);
  expect(getByRole("status")).toHaveTextContent("Earlier request: earlier-request");
  expect(getByRole("status")).toHaveTextContent("Earlier attempt: earlier-attempt");
  expect(getByRole("status")).toHaveTextContent("Input delivery");
  fireEvent.click(getByRole("button", { name: "New chat in this directory" }));
  expect(start).toHaveBeenCalledExactlyOnceWith({ request_id: "earlier-request", attempt_id: "earlier-attempt" });
});

it.each(["[bg-task-result]", "[wiki-maintenance-result]"])("honors human metadata for a typed %s marker", (marker) => {
  const { container, getByText } = render(<MessageBubble sessionId="source-test" message={{
    role: "user", type: "text", content: `${marker} I typed this`,
    tool_input: { request_context: { request_id: "human-1", source: "human" } },
  }} />);
  expect(getByText(`${marker} I typed this`)).toBeTruthy();
  expect(container.querySelector(".msg-user")).toBeTruthy();
  expect(container.querySelector(".msg-bg-result")).toBeNull();
});

it("shows the Wiki return as an automatic notice beside its task cards", () => {
  const { getByText, queryByText, queryByTestId } = render(<MessageBubble sessionId="source-test" onFork={() => {}} message={{
    role: "user", type: "text", content: '[wiki-maintenance-result]\n{"job_id":"internal-reference"}', seq: 5,
    tool_input: { request_context: { request_id: "wiki-1", source: "wiki" } },
  }} />);
  expect(getByText("Wiki maintenance results received")).toBeTruthy();
  expect(queryByText(/internal-reference/)).toBeNull();
  expect(queryByTestId("fork-from-here")).toBeNull();
});

it("shows an automatic ticket handoff and its references in the original chat", () => {
  const { container, getByText } = render(<MessageBubble sessionId="source-test" message={{
    role: "user", type: "text", content: "issues/B.md", seq: 5,
    tool_input: { request_context: { source: "handoff" }, handoff_id: "batch-A" },
  }} />);
  expect(getByText("Ticket handoff · batch-A").tagName).toBe("SUMMARY");
  expect(getByText("issues/B.md").closest("details")).toBeTruthy();
  expect(container.querySelector(".msg-user")).toBeNull();
});

it("does not offer a human rewind target for a structured automatic result", () => {
  const { queryByTestId } = render(<MessageBubble sessionId="source-test" onFork={() => {}} message={{
    role: "user", type: "text", content: "Research completed", seq: 4,
    tool_input: { request_context: { request_id: "research-1", source: "research" } },
  }} />);
  expect(queryByTestId("fork-from-here")).toBeNull();
});

const streaming = "# Heading\n\n```js\nconst x = 1;";

describe("MessageBubble plain mode", () => {
  it("renders streaming text verbatim, without parsing markdown", () => {
    const { container } = render(
      <MessageBubble
        message={{ role: "assistant", type: "text", content: streaming }}
        sessionId="s1"
        plain
      />
    );
    const el = container.querySelector(".msg-streaming-text");
    expect(el).toBeTruthy();
    // The raw characters are on screen — no <h1>, no half-open <pre>.
    expect(el?.textContent).toBe(streaming);
    expect(container.querySelector("h1")).toBeNull();
  });

  it("renders the completed block as markdown", () => {
    const { container } = render(
      <MessageBubble
        message={{ role: "assistant", type: "text", content: "# Heading" }}
        sessionId="s1"
      />
    );
    expect(container.querySelector(".msg-streaming-text")).toBeNull();
    expect(container.querySelector("h1")?.textContent).toBe("Heading");
  });
});

describe("steered marker", () => {
  it("marks a message that was sent into the running turn", () => {
    const { container } = render(
      <MessageBubble
        message={{ role: "user", type: "text", content: "not that file", steered: true }}
        sessionId="s1"
      />
    );
    expect(container.querySelector(".msg-steered-marker")?.textContent).toContain(
      "sent to the running turn"
    );
  });

  it("leaves an ordinary user message unmarked", () => {
    // A queued message and a steered one look identical in the transcript but
    // behave very differently; only the steered one says so.
    const { container } = render(
      <MessageBubble
        message={{ role: "user", type: "text", content: "do this next" }}
        sessionId="s1"
      />
    );
    expect(container.querySelector(".msg-steered-marker")).toBeNull();
  });
});
