import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import fixtures from "../lib/browserProjectionReplay.json";
import { decodeWsEvent } from "../lib/wsEvents";
import { handleWsMessage } from "../hooks/useWebSocket";
import { applyTranscript } from "../lib/transcript";
import { nativeChatMessages } from "../lib/nativeOutput";
import { useSessionStore } from "../stores/sessionStore";
import { MessageBubble } from "./MessageBubble";
import { NativeSubagentDetails } from "./NativeSubagentDetails";

// Python verifies these actual public projections before normalizing long IDs.
const { equal_width_tool_previews: toolPages, unnamed_acp_edit: edits, ...wireSamples } = fixtures;
const samples = wireSamples as Record<string, { event: unknown; prefix?: unknown[]; full?: unknown; message?: unknown; native?: unknown }>;
beforeEach(() => useSessionStore.setState(useSessionStore.getInitialState(), true));
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it.each(["ws", "http"])("opens a thinking-only child from its %s position without a status row", async surface => {
  const { event, native } = fixtures.child_thinking;
  useSessionStore.setState({ token: "original-account" });
  const fetcher = vi.fn(async () => Response.json(native));
  vi.stubGlobal("fetch", fetcher);
  applyTranscript("s", { messages: surface === "http" ? native.messages : [], next_message_seq: surface === "http" ? 2 : 1 });
  handleWsMessage(event);
  const cards = nativeChatMessages(useSessionStore.getState().messages.s);
  expect(cards).toHaveLength(1);
  const view = render(<MessageBubble sessionId="s" message={cards[0]} />);
  expect(view.container).not.toHaveTextContent("private-");
  fireEvent.click(view.getByRole("button", { expanded: false }));
  expect(fetcher).not.toHaveBeenCalled();
  fireEvent.click(view.getByRole("button", { name: "View saved log" }));
  expect(await view.findByText(/private-body/)).toBeVisible();
  expect(fetcher).toHaveBeenCalledExactlyOnceWith("/api/sessions/s/native-details/1?view=browser", expect.anything());
});

it.each(["ws", "http"])("opens the saved thought from its %s notice when the child identity cannot fit", async surface => {
  const { event, message, full } = fixtures.child_thinking_unavailable;
  useSessionStore.setState({ token: "original-account" });
  const fetcher = vi.fn(async () => Response.json(full));
  vi.stubGlobal("fetch", fetcher);
  if (surface === "http") applyTranscript("s", { messages: [message], next_message_seq: 2 });
  else handleWsMessage(event);
  const rows = nativeChatMessages(useSessionStore.getState().messages.s);
  expect(rows.map(row => row.type)).toEqual(["notice"]);
  const view = render(<MessageBubble sessionId="s" message={rows[0]} />);
  expect(view.container).not.toHaveTextContent("private-");
  expect(fetcher).not.toHaveBeenCalled();
  fireEvent.click(view.getByRole("button", { name: "View full message" }));
  expect(await view.findByText(/private-body/)).toBeVisible();
  expect(fetcher).toHaveBeenCalledExactlyOnceWith("/api/sessions/s/messages/1?view=browser", expect.anything());
});

function renderEdit(subject: keyof typeof edits, page: { messages: unknown[] }) {
  if (subject === "child") return render(<NativeSubagentDetails sessionId="s" anchorSeq={0} />);
  expect(applyTranscript("s", { ...page, next_message_seq: 5 })).toBe(true);
  const [message] = nativeChatMessages(useSessionStore.getState().messages.s);
  return render(<MessageBubble sessionId="s" message={message} />);
}

for (const name of ["fixture_edit", "mcp__service__fixture_edit"]) {
  it.each(["root", "child"] as const)(`resolves a cold %s name reference before selecting changes for ${name}`, async subject => {
    useSessionStore.setState({ token: "original-account" });
    const { page, full } = edits[subject];
    const [opening, , , result] = page.messages;
    const refs = ["name", "content"].map((field, index) => ({
      type: "tool_patch", seq: index + 2, patch_mode: "update", tool_patch_omitted: [field],
      detail_ref: `/api/sessions/s/messages/${index + 2}`,
    }));
    const cold = { ...page, oldest_loaded_seq: 4, has_more_messages: true,
      messages: [{ ...result, tool_name: name, tool_context: [opening], tool_context_refs: refs }] };
    const named = { ...full, seq: 2, tool_name: name, tool_input: undefined, content: { mode: "update", name } };
    const fetcher = vi.fn(async (url: string) => Response.json(url.includes("native-details") ? cold :
      url.includes("/messages/2?") ? named : { ...full, tool_name: name }));
    vi.stubGlobal("fetch", fetcher);
    const view = renderEdit(subject, cold);
    const button = await view.findByRole("button", { name: /^Result/ });
    const reads = () => fetcher.mock.calls.map(([url]) => url).filter(url => url.includes("/messages/"));
    expect(reads()).toEqual([]);
    await act(async () => { fireEvent.click(button); });
    const native = name === "fixture_edit";
    const expected = refs.slice(0, native ? 2 : 1).map(ref => ref.detail_ref + "?view=browser");
    expect(reads()).toEqual(expected);
    expect(view.getByText(native ? "+ after" : "Tool output is available in the saved update.")).toBeVisible();
    fireEvent.click(button);
    fireEvent.click(button);
    expect(reads()).toEqual(expected);
  });
}

for (const name of ["ACP tool", "fixture_edit", "mcp__service__fixture_edit", "call_mcp_tool"]) {
it.each(["root", "child"] as const)(`respects ${name} in the %s ACP edit projection without loading arguments`, async (subject) => {
  useSessionStore.setState({ token: "original-account" });
  const { page, full } = structuredClone(edits[subject]);
  for (const row of [...page.messages, full]) row.tool_name = name;
  const fetcher = vi.fn(async (url: string) => Response.json(url.includes("native-details") ? page : full));
  vi.stubGlobal("fetch", fetcher);
  const view = renderEdit(subject, page);
  if (name.startsWith("mcp__") || name === "call_mcp_tool") {
    if (subject === "root") fireEvent.click(await view.findByRole("button", { name: /^Result/ }));
    expect(await view.findByText("Tool output is available in the saved update.")).toBeVisible();
    expect(fetcher).toHaveBeenCalledTimes(subject === "child" ? 1 : 0);
    return;
  }
  const button = await view.findByRole("button", { name: /^Result/ });
  expect(fetcher).toHaveBeenCalledTimes(subject === "child" ? 1 : 0);
  fireEvent.click(button);
  expect(await view.findByText("+ after")).toBeVisible();
  expect(fetcher.mock.calls.map(([url]) => url).filter(url => url.includes("/messages/"))).toEqual([
    "/api/sessions/s/messages/3?view=browser",
  ]);
});
}

it("preserves known tool text when a real narrower preview has the same string length", () => {
  const sessionId = "sample-session";
  const { wide, narrow } = toolPages;
  const name = wide.messages[0].tool_name!;
  const body = wide.messages[1].content!;
  expect(narrow.messages[0].tool_context[0].tool_name).toHaveLength(name.length);
  expect(narrow.messages[0].content).toHaveLength(body.length);

  expect(applyTranscript(sessionId, wide)).toBe(true);
  expect(applyTranscript(sessionId, narrow)).toBe(true);
  const store = useSessionStore.getState();
  const [call] = nativeChatMessages(store.messages[sessionId]);
  expect({ name: call.tool_name, body: call.tool_output_message?.content }).toEqual({ name, body });
  expect(call.tool_input).toEqual({ file_path: "/known-path" });
  expect(store.messages[sessionId].map((row) => row.seq)).toEqual([3]);
  expect(store.oldestSeq[sessionId]).toBe(3);
});

it.each(["recovery", "async_question", "missing_final"])("preserves %s semantics after real server minimization", (kind) => {
  const sample = samples[kind];
  expect(decodeWsEvent(sample.event).kind).toBe("event");
  applyTranscript("sample-session", { messages: sample.prefix, next_message_seq: sample.prefix!.length });
  handleWsMessage(sample.event);
  const messages = useSessionStore.getState().messages["sample-session"];
  const message = messages.at(-1)!;
  const view = render(<MessageBubble sessionId="sample-session" message={message} />);
  expect(view.getByRole("button", { name: "View full message" })).toBeVisible();
  if (kind === "recovery") expect(view.getByText("Recovering · attempt 1/2")).toBeVisible();
  else if (kind === "async_question") expect(view.getByRole("region", { name: "Question for you" })).toBeVisible();
  else {
    expect(message.outcome).toMatchObject({ final_answer: {
      thread_id: "native-root", turn_id: "turn", message_seqs: [0],
    }, recording_issues: { native_final_missing: 1 } });
    expect(messages[0]).toMatchObject({ seq: 0, role: "assistant", content: "Saved final candidate",
      runtime_metadata: { request_id: "request", attempt_id: "attempt", native: { phase: "final_answer" } } });
    expect(view.getByText(/A declared final answer is missing from the saved transcript\./)).toBeVisible();
    expect(view.queryByText("Completion details")).not.toBeInTheDocument();
    expect(view.queryByText("Model output was saved.")).not.toBeInTheDocument();
  }
});

it.each(["command_inline", "command_preview", "command_unavailable"].flatMap((kind) =>
  ["http", "ws", "native"].map((surface) => ({ kind, surface }))))(
  "hides only the injected command prefix through real $kind / $surface projections and full reads", async ({ kind, surface }) => {
    const sample = samples[kind];
    useSessionStore.setState({ token: "original-account" });
    const fetcher = vi.fn(async (url: string) => Response.json(url.includes("native-details") ? sample.native : sample.full));
    vi.stubGlobal("fetch", fetcher);
    let view;
    if (surface === "native") {
      view = render(<NativeSubagentDetails sessionId="sample-session" anchorSeq={0} />);
      await view.findByText(/Observed helper state/);
    } else {
      if (surface === "http") applyTranscript("sample-session", { messages: [sample.message], next_message_seq: 2 });
      else handleWsMessage(sample.event);
      const message = useSessionStore.getState().messages["sample-session"].at(-1)!;
      view = render(<MessageBubble sessionId="sample-session" message={message} />);
    }
    expect(view.container).not.toHaveTextContent("[输出已缩短：");
    if (kind !== "command_unavailable") {
      fireEvent.click(view.getByRole("button", { name: /^Result/ }));
    }
    if (kind !== "command_inline") {
      // Both tool surfaces load on expansion. Only identity notices
      // need an explicit saved-record read.
      if (kind === "command_unavailable") {
        fireEvent.click(await view.findByRole("button", { name: "View full message" }));
      }
      await waitFor(() => expect(fetcher).toHaveBeenCalledWith("/api/sessions/sample-session/messages/1?view=browser", expect.anything()));
    }
    await waitFor(() => expect(view.container).toHaveTextContent("HEAD"));
    expect(view.container).toHaveTextContent("TAIL");
    expect(view.container).toHaveTextContent("[... 中段已省略 ...]");
    expect(view.container).not.toHaveTextContent("[输出已缩短：");
  },
);

it.each(["unavailable_question", "unavailable_small_question"])("expands %s from a real WS notice into a complete readonly question record", async (kind) => {
  const sample = samples[kind];
  expect(decodeWsEvent(sample.event).kind).toBe("event");
  useSessionStore.setState({ token: "original-account" });
  handleWsMessage(sample.event);
  const message = useSessionStore.getState().messages["sample-session"][0];
  const live = useSessionStore.getState().subagents;
  vi.stubGlobal("fetch", vi.fn(async () => Response.json(sample.full)));
  const view = render(<MessageBubble sessionId="sample-session" message={message} />);
  fireEvent.click(view.getByRole("button", { name: "View full message" }));
  await waitFor(() => expect(view.getByText(/native-root/)).toBeVisible());
  expect(view.getByText(/Original unavailable option/)).toBeVisible();
  expect(view.queryByRole("button", { name: "Submit" })).not.toBeInTheDocument();
  expect(useSessionStore.getState().subagents).toBe(live);
});
