import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { nativeChatMessages } from "../lib/nativeOutput";
import { applyTranscript } from "../lib/transcript";
import { normalizeMessage, type MessageInput } from "../lib/turnOutcome";
import { useSessionStore } from "../stores/sessionStore";
import { deferred } from "../test-support/deferred";
import { MessageBubble } from "./MessageBubble";
import { chatProjectionIndex, matchTranscriptTransfers, recordTranscriptOutput, emptyPausedOutput } from "./chatOutputVisibility";

const runtime_metadata = { request_id: "r", attempt_id: "a", tool_call_id: "call", record: {
  version: 1, source: { kind: "acp", session_id: "root", root_session_id: "root" },
} } as const;
const opening = { role: "assistant", type: "tool_use", seq: 1, runtime_metadata, tool_name: "edit_file" } as const;
const update = (seq: number, fields: object): MessageInput => ({
  role: "tool", type: "tool_patch", seq, runtime_metadata, content: { mode: "update", ...fields },
});
const preview = (seq: number, field: "name" | "raw_input" | "content"): MessageInput => ({
  ...update(seq, {}), body_state: "preview", detail_ref: `/api/sessions/s/messages/${seq}`, tool_patch_omitted: [field],
});
const result = { role: "tool", type: "tool_result", seq: 4, runtime_metadata, content: "", is_error: false,
  tool_input: { acp_output: "content", _acp: { status: "completed" } } } as const;
const diff = { type: "diff", path: "/saved.ts", oldText: "before", newText: "after" };
const rows = [opening, preview(2, "raw_input"), preview(3, "content"), result];
function bubble(messages: MessageInput[]) {
  const [message] = nativeChatMessages(messages.map(normalizeMessage));
  return <MessageBubble sessionId="s" message={message} />;
}
const expand = () => fireEvent.click(screen.getByRole("button", { name: /^Result/ }));
beforeEach(() => {
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "owned", connected: true });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("uses the current change writer's path evidence after settlement and drops it on clear", () => {
  const initial = [opening, update(3, { content: [diff] }), result];
  const view = render(bubble(initial));
  expand();
  expect(screen.queryByText(/conflicting paths/i)).toBeNull();
  const replacement = { ...update(5, { content: [{ ...diff, path: "/another.ts" }] }),
    tool_input: { _acp: { version: 1, kind: "edit", ambiguous_paths: true } } };
  view.rerender(bubble([...initial, replacement]));
  expect(screen.getByText("/another.ts")).toBeVisible();
  expect(screen.getByText(/conflicting paths/i)).toBeVisible();
  view.rerender(bubble([...initial, replacement, update(6, { content: [] })]));
  expect(screen.queryByText(/conflicting paths|another\.ts/i)).toBeNull();
});

it.each(["failed", "cancelled"])("identifies the saved %s outcome even without a body", status => {
  render(bubble([opening, { ...result, is_error: true, tool_input: { acp_output: "content", _acp: { status } } }]));
  expect(screen.getByRole("button", { name: /^Error/ })).toHaveTextContent(new RegExp(status, "i"));
});

it("shows inline content alongside a pending raw output", () => {
  const view = render(bubble([opening, update(2, { content: [{ type: "text", text: "saved block" }] }),
    { ...preview(3, "content"), tool_patch_omitted: ["raw_output"] },
    { ...result, tool_input: { ...result.tool_input, acp_output: "raw_output" } }]));
  expect(screen.getByRole("button", { name: /^Result/ })).toHaveTextContent("saved block");
  expand();
  const detail = view.container.querySelector(".msg-tool-result .tool-detail");
  expect(detail).toHaveTextContent("saved block");
  expect(detail).toHaveTextContent("available in the saved update");
});

it("keeps a supplementary character intact across bounded saved text sections", () => {
  const prefix = "a".repeat(4095);
  const view = render(bubble([opening, update(3, { content: [{ ...diff, oldText: null, newText: prefix + "🌐end" }] }), result]));
  expand();
  const section = () => view.container.querySelector(".tool-detail pre")?.textContent;
  expect(section()).toBe(prefix);
  fireEvent.click(screen.getByRole("button", { name: "Next section" }));
  expect(section()).toBe("🌐end");
});

it("keeps the verified exit on collapse while previewing a new independent block", async () => {
  const fetch = vi.fn(async () => Response.json(update(3, { raw_output: { output: "saved stdout", exit_code: 7 } })));
  vi.stubGlobal("fetch", fetch);
  const history: MessageInput[] = [command, { ...preview(3, "content"), tool_patch_omitted: ["raw_output"] },
    { ...result, tool_input: { ...result.tool_input, acp_output: "raw_output" } }];
  const view = render(bubble(history));
  expand();
  expect(await screen.findByText("saved stdout")).toBeVisible();
  expand();
  const header = screen.getByRole("button", { name: /^Result/ });
  expect(header).toHaveTextContent("Exit 7");
  expect(header).toHaveTextContent("saved stdout");
  view.rerender(bubble([...history, update(5, { content: [{ type: "text", text: "new block" }] })]));
  expect(header).toHaveTextContent("new block");
  expect(header).toHaveTextContent("Exit 7");
  expand();
  expect(view.container.querySelector(".msg-tool-result .tool-detail")?.textContent).toBe("saved stdout\n\nnew block");
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("keeps a completed change read across reconnects in the same view", async () => {
  const fetch = vi.fn(async () => Response.json(update(3, { content: [diff] })));
  vi.stubGlobal("fetch", fetch);
  render(bubble(rows));
  expand();
  expect(await screen.findByText("+ after")).toBeVisible();
  act(() => useSessionStore.setState({ connected: false }));
  expect(screen.getByText("+ after")).toBeVisible();
  act(() => useSessionStore.setState({ connected: true }));
  expand();
  expand();
  expect(screen.getByText("+ after")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(1);
});

it.each(["account", "window"])("drops a completed change before opening the same sequence in a new %s", async event => {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json(update(3, { content: [diff] })))
    .mockResolvedValueOnce(Response.json(update(3, { content: [{ ...diff, newText: "fresh" }] })));
  vi.stubGlobal("fetch", fetch);
  render(bubble(rows));
  expand();
  expect(await screen.findByText("+ after")).toBeVisible();
  act(() => useSessionStore.setState(event === "account"
    ? { accountGeneration: 99 } : { messageWindows: { s: Symbol("successor") } }));
  expect(screen.queryByText("+ after")).toBeNull();
  expect(screen.getByRole("button", { name: /^Result/ })).toHaveAttribute("aria-expanded", "false");
  expand();
  expect(screen.queryByText("+ after")).toBeNull();
  expect(await screen.findByText("+ fresh")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(2);
});

it("opens the saved change in one click without reading the separate arguments", async () => {
  const fetch = vi.fn(async () => Response.json(update(3, { content: [diff] })));
  vi.stubGlobal("fetch", fetch);
  render(bubble(rows));
  expect(fetch).not.toHaveBeenCalled();
  expand();
  expect(fetch).toHaveBeenCalledWith("/api/sessions/s/messages/3?view=browser", expect.anything());
  expect(await screen.findByText("- before")).toBeVisible();
  expect(screen.getByText("+ after")).toBeVisible();
  expand();
  expand();
  expect(screen.getByText("+ after")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("shows only saved changes with context, flags conflicting paths and preserves non-diff content", () => {
  const context = Array.from({ length: 30 }, (_, i) => "line " + i).join("\n");
  const edits = [{ ...diff, oldText: context + "\nbefore", newText: context + "\nafter" },
    { type: "diff", path: "/other", newText: "new only" },
    { type: "content", content: { type: "resource_link", uri: "file:///evidence" } }];
  render(bubble([{ ...opening, tool_input: { Path: "/unexpected" } },
    update(3, { content: edits, raw_output: {} }), result]));
  expect(screen.getByRole("button", { name: /^Result/ })).not.toHaveTextContent("{}");
  expand();
  expect(screen.getByText(/conflicting paths/i)).toBeVisible();
  expect(screen.getByText("- before")).toBeVisible();
  expect(screen.getByText("+ after")).toBeVisible();
  expect(screen.queryByText(/line 10/)).toBeNull();
  expect(screen.getByText(/unchanged lines/)).toBeVisible();
  expect(screen.getByText("/other")).toBeVisible();
  expect(screen.getByText("new only")).toBeVisible();
  expect(screen.getByText(/original unavailable/i)).toBeVisible();
  expect(screen.getByText(/file:\/\/\/evidence/)).toBeVisible();
});

const command = { ...opening, tool_name: "run_command", tool_input: { CommandLine: "echo sample" } };
const notice = "[输出已缩短：仅保存收到输出的头尾，中间未归档；以下不是完整日志。]\n";
const separator = "\n[... 中段已省略 ...]\n";
it("separates command exit from completion and respects literal output and the current capture", () => {
  const head = notice + "🌐\nC:\\new";
  const tail = "saved/log";
  const capture = { state: "head_tail", received_chars: [...head, ...tail].length + 300, omitted_chars: 300 };
  const output = notice + head + separator + tail;
  const patch = { ...update(2, { raw_output: { output, exit_code: 7, command_id: "id" } }),
    tool_input: { output_capture: { raw_output: capture } } };
  const view = render(bubble([command, patch, result]));
  expect(screen.getByRole("button", { name: /run_command/ })).toHaveTextContent("echo sample");
  expect(screen.getByRole("button", { name: /^Result/ })).toHaveTextContent("Exit 7");
  expect(view.container.querySelector("[data-tool-result-error]")).toHaveTextContent("Exit 7");
  expand();
  expect(view.container.querySelector(".msg-tool-result .tool-detail")?.textContent).toContain(head + separator + tail);
  expect(view.container.textContent?.split(notice)).toHaveLength(2);
  expect(screen.getAllByText(/300 of .* characters omitted/)).toHaveLength(1);
  view.rerender(bubble([command, patch, result, update(5, { raw_output: { output, exit_code: "0" } })]));
  expect(view.container.querySelector(".msg-tool-result .tool-detail")?.textContent).toContain(output);
  expect(screen.queryByText(/characters omitted|Exit /)).toBeNull();
});

it("folds only a verified empty success into the call, preserving state, progress and late output", () => {
  const progress = { ...opening, tool_name: "update_steps", tool_input: { Step: "Checking" } };
  const view = render(bubble([progress, result]));
  expect(view.container.querySelector(".msg-tool-result")).toBeNull();
  const call = screen.getByRole("button", { name: /update_steps/ });
  expect(call).toHaveTextContent("Completed");
  fireEvent.click(call);
  expect(screen.getByText(/Checking/)).toBeVisible();
  expect(screen.getByText("Tool did not report output.")).toBeVisible();
  for (const [raw_output, expected] of [[null, "Tool reported null output."], ["", "Tool reported empty output."]] as const) {
    view.rerender(bubble([progress, result, update(5, { raw_output })]));
    expect(screen.getByText(expected)).toBeVisible();
  }
  for (const raw_output of [0, false, {}, "{}"]) {
    view.rerender(bubble([progress, result, update(5, { raw_output })]));
    expect(screen.getByRole("button", { name: /^Result/ })).toHaveTextContent(String(typeof raw_output === "object" ? "{}" : raw_output));
  }
  for (const state of [{ is_error: true }, { is_error: undefined }, { tool_receipt_deferred: true },
    { tool_input: { acp_output: "content", _acp: { status: "cancelled" } } }]) {
    view.rerender(bubble([progress, { ...result, ...state }]));
    expect(view.container.querySelector(".msg-tool-result")).toBeVisible();
  }
  view.rerender(bubble([progress, preview(3, "content"), result]));
  expect(view.container.querySelector(".msg-tool-result")).toBeVisible();
  view.rerender(bubble([{ ...progress, tool_name: "mcp__service__run_command" }, result]));
  expect(view.container.querySelector(".msg-tool-result")).toBeVisible();
});

it("waits for the verified opening, rejects another call's update and retries the same row", async () => {
  const { promise, resolve: release } = deferred<Response>();
  const fetch = vi.fn().mockReturnValueOnce(promise)
    .mockResolvedValueOnce(Response.json({ ...update(3, { content: [diff] }),
      runtime_metadata: { ...runtime_metadata, attempt_id: "wrong" } }))
    .mockResolvedValueOnce(Response.json(update(3, { content: [diff] })));
  vi.stubGlobal("fetch", fetch);
  render(bubble([{ ...result, tool_context_deferred: true }]));
  expand();
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(["/api/sessions/s/messages/4/tool-context"]);
  await act(async () => release(Response.json({ message: result, predecessors: rows.slice(0, 3), references: [] })));
  expect(await screen.findByRole("alert")).toHaveTextContent(/does not match/);
  expect(screen.queryByText("+ after")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: /Retry saved changes/ }));
  expect(await screen.findByText("+ after")).toBeVisible();
  expect(fetch.mock.calls.slice(1).map(([url]) => url)).toEqual(Array(2).fill("/api/sessions/s/messages/3?view=browser"));
});

it.each(["replace", "clear", "window", "account", "reconnect"])("retires an obsolete change read on %s", async (event) => {
  const { promise, resolve: release } = deferred<Response>();
  const fetch = vi.fn().mockReturnValueOnce(promise)
    .mockResolvedValue(Response.json(update(3, { content: [{ ...diff, newText: "successor" }] })));
  vi.stubGlobal("fetch", fetch);
  const view = render(bubble(rows));
  expand();
  const signal = fetch.mock.calls[0][1].signal;
  act(() => {
    if (event === "window") useSessionStore.setState({ messageWindows: { s: Symbol("new") } });
    else if (event === "account") useSessionStore.setState({ accountGeneration: 99 });
    else if (event === "reconnect") {
      useSessionStore.setState({ connected: false });
      useSessionStore.setState({ connected: true });
    } else view.rerender(bubble([...rows, update(5, { content: event === "clear" ? [] : [{ ...diff, newText: "current" }] })]));
  });
  await act(async () => release(Response.json(update(3, { content: [diff] }))));
  expect(signal.aborted).toBe(true);
  expect(screen.queryByText("+ after")).toBeNull();
  if (event === "replace") expect(screen.getByText("+ current")).toBeVisible();
  if (event === "reconnect") expect(await screen.findByText("+ successor")).toBeVisible();
  else expect(fetch).toHaveBeenCalledTimes(1);
});

const independentText = { raw_output: { output: "" }, content: [{ type: "text", text: "independent text" }] };

it("previews independent text while reporting the empty command field in detail", () => {
  const view = render(bubble([command, update(3, independentText), result]));
  expect(screen.getByRole("button", { name: /^Result/ })).toHaveTextContent("independent text");
  expand();
  const body = view.container.querySelector(".msg-tool-result .tool-detail");
  expect(body).toHaveTextContent("independent text");
  expect(body).toHaveTextContent("Tool reported empty output.");
  view.rerender(bubble([command, update(3, { ...independentText, raw_output: { output: null } }), result]));
  expect(body).toHaveTextContent("Tool reported null output.");
});

it.each(["completed", "failed", "cancelled", "unknown"])("only hides a successful numeric zero (%s)", status => {
  const settlement = { ...result, tool_input: { acp_output: "raw_output", _acp: { status } } };
  const zero = update(3, { raw_output: { exit_code: 0 } });
  const view = render(bubble([command, zero, settlement]));
  const label = screen.getByRole("button", { name: /^(Result|Error)/ });
  if (status === "completed") expect(label).not.toHaveTextContent("Exit 0");
  else expect(label).toHaveTextContent("Exit 0");
  if (status === "unknown") expect(label).toHaveTextContent("Unknown");
  view.rerender(bubble([command, zero, { ...settlement, is_error: true }]));
  expect(screen.getByRole("button", { name: /^Error/ })).toHaveTextContent("Exit 0");
});

it.each(["change", "exit", "independent text"])("rechecks queued output at the opening and counts the first readable %s once", kind => {
  const pending = emptyPausedOutput();
  const state = useSessionStore.getState();
  const call = kind === "change" ? opening : command;
  const output = kind === "exit" ? { raw_output: { exit_code: 7 } } : kind === "change" ? { content: [diff] } : independentText;
  let before = { ...state, messages: { s: [normalizeMessage(call)] }, oldestSeq: { s: 1 }, lastAppliedSeq: { s: 1 } };
  const messages: MessageInput[] = [call];
  const deliver = (...next: MessageInput[]) => {
    messages.push(...next);
    const current = { ...before, messages: { s: messages.map(normalizeMessage) }, lastAppliedSeq: { s: messages.at(-1)!.seq! } };
    recordTranscriptOutput(pending, "s", current, before, matchTranscriptTransfers("s", current, before));
    before = current;
    return chatProjectionIndex(nativeChatMessages(current.messages.s));
  };
  deliver(result);
  if (kind === "exit") deliver(update(5, { raw_output: { exit_code: 0 } }));
  expect(pending.saved.size).toBe(0);
  deliver(update(6, output));
  expect([...pending.saved.keys()]).toEqual([4]);
  deliver({ ...preview(7, "content"), tool_patch_omitted: [kind === "exit" ? "raw_output" : "content"] });
  expect(pending.saved.size).toBe(0);
  const shown = deliver(update(8, output));
  expect([...pending.saved.keys()]).toEqual([4]);
  expect(shown.tools.get(4)?.index).toBe(0);
  pending.saved.clear();
  deliver();
  deliver(update(9, output));
  expect(pending.saved.size).toBe(0);
});

it("discards an omitted name read superseded by a connector before fetching the current change", async () => {
  const { promise, resolve: release } = deferred<Response>();
  const fetch = vi.fn().mockReturnValueOnce(promise)
    .mockResolvedValueOnce(Response.json(update(3, { content: [diff] })));
  vi.stubGlobal("fetch", fetch);
  const page: MessageInput = { ...result, tool_name: "mcp__service__fixture_edit",
    tool_input: { acp_output: "content", _acp: { version: 1, kind: "edit", status: "completed" } },
    tool_context: [{ ...opening, tool_name: "ACP tool" }],
    tool_context_refs: [
      { type: "tool_patch", seq: 2, patch_mode: "update", tool_patch_omitted: ["name"], detail_ref: "/api/sessions/s/messages/2" },
      { type: "tool_patch", seq: 3, patch_mode: "update", tool_patch_omitted: ["content"], detail_ref: "/api/sessions/s/messages/3" },
    ] };
  const view = render(bubble([page]));
  expect(fetch).not.toHaveBeenCalled();
  expand();
  expect(fetch).toHaveBeenCalledWith("/api/sessions/s/messages/2?view=browser", expect.anything());
  expect(screen.getByText("Tool output is available in the saved update.")).toBeVisible();
  view.rerender(bubble([page, update(5, { name: "mcp__service__fixture_edit" })]));
  expect(fetch.mock.calls[0][1].signal.aborted).toBe(true);
  await act(async () => release(Response.json(update(2, { name: "fixture_edit" }))));
  expect(fetch).toHaveBeenCalledTimes(1);
  view.rerender(bubble([page, update(5, { name: "fixture_edit" })]));
  expect(await screen.findByText("+ after")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(fetch).toHaveBeenLastCalledWith("/api/sessions/s/messages/3?view=browser", expect.anything());
});

it("retries a name writer missing its field and respects a newer clear", async () => {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json(update(2, { raw_input: {} })))
    .mockResolvedValueOnce(Response.json(update(2, { name: "edit_file" })));
  vi.stubGlobal("fetch", fetch);
  const initial = [opening, preview(2, "name"), rows[2], result];
  const view = render(bubble(initial));
  expand();
  expect(await screen.findByRole("alert")).toHaveTextContent("does not match");
  view.rerender(bubble([...initial, update(5, { content: [] })]));
  await act(async () => { fireEvent.click(screen.getByText("Retry saved changes")); });
  expect(screen.queryByRole("alert")).toBeNull();
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(Array(2).fill("/api/sessions/s/messages/2?view=browser"));
});

it.each(["completed", "in flight"])("keeps one change read (%s) when paging turns its name reference into a preview", async phase => {
  const name = "fixture_edit";
  const ref = "/api/sessions/s/messages/2";
  const start = { ...opening, tool_name: "ACP tool" };
  const settlement = { ...result, seq: 3, tool_name: name, tool_context: [start],
    tool_input: { acp_output: "content", _acp: { version: 1, kind: "edit", status: "completed" } },
    tool_context_refs: [{ seq: 2, type: "tool_patch", patch_mode: "update",
      tool_patch_omitted: ["name", "content"], detail_ref: ref }] };
  expect(applyTranscript("s", { messages: [settlement], next_message_seq: 4, oldest_loaded_seq: 3,
    has_more_messages: true })).toBe(true);
  const { promise, resolve: release } = deferred<Response>();
  const fetch = vi.fn().mockReturnValueOnce(promise)
    .mockImplementation(() => deferred<Response>().promise);
  const complete = () => act(async () => release(Response.json(update(2, { name, content: [diff] }))));
  vi.stubGlobal("fetch", fetch);
  const { messageWindows, prependMessages } = useSessionStore.getState();
  const chat = () => <MessageBubble sessionId="s" message={nativeChatMessages(useSessionStore.getState().messages.s)[0]} />;
  const view = render(chat());
  const button = screen.getByRole("button", { name: /^Result/ });
  fireEvent.click(button);
  if (phase === "completed") {
    await complete();
    expect(screen.getByText("+ after")).toBeVisible();
  }
  act(() => {
    const page = [start, { ...preview(2, "content"), tool_name: name, content: { mode: "update", name } }];
    expect(prependMessages("s", page, 1, false, { window: messageWindows.s, beforeSeq: 3 })).toEqual({ state: "merged", added: 2 });
  });
  view.rerender(chat());
  expect(useSessionStore.getState().messageWindows.s).toBe(messageWindows.s);
  expect(button).toHaveAttribute("aria-expanded", "true");
  if (phase === "in flight") {
    expect(fetch.mock.calls[0][1].signal.aborted).toBe(false);
    await complete();
  }
  expect(fetch.mock.calls.map(([url]) => url)).toEqual([ref + "?view=browser"]);
  expect(screen.getByText("+ after")).toBeVisible();
});

it("rejects a partial response for a combined name and change reference", async () => {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json(update(3, { name: "edit_file" })))
    .mockResolvedValueOnce(Response.json(update(3, { name: "edit_file", content: [diff] })));
  vi.stubGlobal("fetch", fetch);
  render(bubble([opening, rows[1], { ...preview(3, "content"), tool_patch_omitted: ["name", "content"] }, result]));
  expand();
  expect(await screen.findByRole("alert")).toHaveTextContent("does not match");
  fireEvent.click(screen.getByText("Retry saved changes"));
  expect(await screen.findByText("+ after")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(2);
});

it("reads a name and change saved on the same row only once", async () => {
  const fetch = vi.fn(async () => Response.json(update(3, { name: "edit_file", content: [diff] })));
  vi.stubGlobal("fetch", fetch);
  render(bubble([opening, rows[1], { ...preview(3, "content"), tool_patch_omitted: ["name", "content"] }, result]));
  expand();
  expect(await screen.findByText("+ after")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledWith("/api/sessions/s/messages/3?view=browser", expect.anything());
});

it.each(["name", "raw_input"] as const)("resolves a compact opening before selecting the change with a separate %s reference", async field => {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json(opening));
  if (field === "name") fetch.mockResolvedValueOnce(Response.json(update(2, { name: "edit_file" })));
  fetch.mockResolvedValueOnce(Response.json(update(3, { content: [diff] })));
  vi.stubGlobal("fetch", fetch);
  render(bubble([{ ...result, tool_context_refs: [
    { type: "tool_use", seq: 1, detail_ref: "/api/sessions/s/messages/1" },
    { type: "tool_patch", seq: 2, patch_mode: "update", tool_patch_omitted: [field], detail_ref: "/api/sessions/s/messages/2" },
    { type: "tool_patch", seq: 3, patch_mode: "update", tool_patch_omitted: ["content"], detail_ref: "/api/sessions/s/messages/3" },
  ] }]));
  expand();
  expect(await screen.findByText("+ after")).toBeVisible();
  const expected = field === "name" ? [1, 2, 3] : [1, 3];
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(expected.map(seq => `/api/sessions/s/messages/${seq}?view=browser`));
});

it("rejects a foreign session even if its sequence and invocation happen to match", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ ...update(3, { content: [diff] }), session_id: "other" })));
  render(bubble(rows));
  expand();
  expect(await screen.findByRole("alert")).toHaveTextContent("does not match");
  expect(screen.queryByText("+ after")).toBeNull();
});

it("pages a large rewrite without rendering a full matrix or unbounded first page", () => {
  const text = (prefix: string) => Array.from({ length: 2000 }, (_, i) => prefix + i).join("\n");
  const view = render(bubble([opening, update(3, { content: [{ ...diff, oldText: text("old"), newText: text("new") }] }), result]));
  expand();
  expect(screen.getByText(/Large change/)).toBeVisible();
  expect(view.container.textContent?.length).toBeLessThan(4000);
  expect(screen.queryByText(/new1999/)).toBeNull();
  fireEvent.click(screen.getAllByRole("button", { name: "Next section" })[0]);
  expect(screen.getByText(/old75\b/)).toBeVisible();
});

it("preserves a literal command object and the output when only a secondary field needs reading", () => {
  const view = render(bubble([command, update(2, { raw_output: {} }), result]));
  expect(screen.getByRole("button", { name: /^Result/ })).toHaveTextContent("{}");
  view.rerender(bubble([command, update(2, { raw_output: { output: "saved stdout", exit_code: 0 } }), preview(3, "content"), result]));
  expect(screen.getByRole("button", { name: /^Result/ })).not.toHaveTextContent("Exit 0");
  expect(screen.getByRole("button", { name: /^Result/ })).toHaveTextContent("saved stdout");
  expand();
  expect(view.container.querySelector(".tool-detail")?.textContent).toContain("saved stdout");
});

it("keeps saved plain content readable after a file tool replaces its diff", () => {
  const text = "literal\\n\nnext line";
  const view = render(bubble([opening, update(3, { raw_output: {}, content: [diff] }), result,
    update(5, { content: [{ type: "content", content: { type: "text", text } }] })]));
  expand();
  expect(view.container.querySelector(".msg-tool-result .tool-detail")?.textContent).toBe(text);
  expect(screen.queryByText("+ after")).toBeNull();
});

it.each([
  ["read", "completed"], ["read", "failed"], ["search", "completed"], ["search", "failed"],
])("preserves literal escapes and actual newlines in expanded ACP %s output (%s)", (kind, status) => {
  const is_error = status === "failed";
  const text = (is_error ? "Permission denied" : "Match found") + "\nMore context: literal \\n\n  indented\n";
  const meta = { _acp: { version: 1, kind, status }, acp_output: "content" };
  const plain = { type: "text", text };
  const block = kind === "read" ? { type: "content", content: plain } : plain;
  const tool_name = kind === "read" ? "read_file" : "search_files";
  const view = render(bubble([{ ...opening, tool_name },
    update(3, { content: [block] }), { ...result, is_error, tool_input: meta }]));
  const button = screen.getByRole("button", { name: is_error ? /Failed.*Permission denied/ : tool_name });
  expect(button).not.toHaveTextContent("More context");
  fireEvent.click(button);
  const detail = view.container.querySelector(".msg-tool-result .tool-detail")!;
  const selection = window.getSelection()!;
  selection.selectAllChildren(detail);
  expect(selection.toString()).toBe(text);
  selection.removeAllRanges();
});

it("keeps structured ACP read blocks intact when showing plain text alongside them", () => {
  const text = "first\\n\nsecond";
  const resource = { type: "content", content: { type: "resource_link", uri: "file:///saved.txt" } };
  const meta = { _acp: { version: 1, kind: "read", status: "completed" }, acp_output: "content" };
  const view = render(bubble([{ ...opening, tool_name: "read_file" },
    update(3, { content: [{ type: "text", text }, resource] }), { ...result, tool_input: meta }]));
  fireEvent.click(screen.getByRole("button", { name: "read_file" }));
  expect(view.container.querySelector(".msg-tool-result .tool-detail")?.textContent)
    .toBe(text + "\n\n" + JSON.stringify(resource, null, 2));
});

it("filters sensitive ACP failure text even when a later block looks safe", () => {
  const blocks = [{ type: "text", text: "Bearer abc123" }, { type: "text", text: "Next line" }];
  render(bubble([{ ...opening, tool_name: "read_file" }, update(3, { content: blocks }),
    { ...result, is_error: true, tool_input: { _acp: { version: 1, kind: "read", status: "failed" }, acp_output: "content" } }]));
  expect(screen.getByRole("button", { name: "read_file Failed" })).toBeVisible();
});

it("loads a named read's omitted output only when its single heading opens", async () => {
  const meta = { _acp: { version: 1, kind: "read", status: "completed" }, acp_output: "content" };
  const text = "Saved lines\\n\nsecond";
  const fetch = vi.fn(async () => Response.json(update(3, { content: [{ type: "text", text }] })));
  vi.stubGlobal("fetch", fetch);
  const view = render(bubble([{ ...opening, tool_name: "read_file" }, preview(3, "content"),
    { ...result, tool_input: meta }]));
  expect(fetch).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: /^Result/ })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "read_file" }));
  expect((await screen.findByText(/Saved lines/)).textContent).toBe(text);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(view.container).not.toHaveTextContent("available in the saved update");
});
