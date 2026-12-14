import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { VirtuosoMockContext } from "react-virtuoso";
import { ChatView } from "./ChatView";
import { mockChatViewport } from "./chatViewport.test-support";
import { useSessionStore, type SessionInfo } from "../stores/sessionStore";
import { sessions } from "../lib/sessionList";
import { deferred } from "../test-support/deferred";

const a = { id: "draft-chat-a", name: "A", status: "idle", backend: "codex", created_at: "2026-11-08", working_dir: "/tmp" } as SessionInfo;
const b = { ...a, id: "draft-chat-b", name: "B" };
const saved = 'octopus.text-draft.v1:["chat-owner","chat","shared"]';
const openings = 'octopus.text-draft.v1:["chat-owner","opening-receipts","chat","shared"]';
const pending = (sessionId: string, clientId: string, text = "Old opening") =>
  ({ sessionId, clientId, text, fileIds: ["original-file"], originalDraft: true });
const retryOpening = "Retry admission confirmation";
const pickFile = () => fireEvent.change(screen.getByTestId("attachment-file-input"), {
  target: { files: [new File(["new"], "new.txt", { type: "text/plain" })] },
});
const box = () => screen.getByRole<HTMLTextAreaElement>("textbox");
const edit = (value: string) => fireEvent.change(box(), { target: { value } });
const confirmIdentity = () => act(() => useSessionStore.getState().setIdentity({ user_id: "chat-owner", label: "Chat owner", is_admin: false }));
function mount(sendMessage = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>()) {
  return { ...render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={sendMessage} interrupt={vi.fn()} answerQuestion={vi.fn()} connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
  </VirtuosoMockContext.Provider>), sendMessage };
}
beforeEach(() => {
  mockChatViewport();
  useSessionStore.getState().setToken("");
  sessionStorage.clear();
  useSessionStore.getState().setToken("chat-draft-test");
  useSessionStore.setState({ activeSessionId: a.id, sessions: [a, b], archivedSessions: [], agents: [], messages: {},
    pendingQuestions: {}, streamingText: {}, dispatchStates: {}, dispatchUnavailable: {}, pendingForks: {}, credentials: [] });
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([])));
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); useSessionStore.getState().setToken(""); });

const arrow = (key: "ArrowUp" | "ArrowDown") => {
  box().setSelectionRange(box().value.length, box().value.length);
  fireEvent.keyDown(box(), { key });
};
const prompt = (seq: number, content: string) => ({ seq, role: "user" as const, type: "text", content });

it.each(["same", "clear"])("merges all saved openings after a pre-identity edit (%s)", async mode => {
  sessionStorage.setItem(saved, "Old opening");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "one"), pending(a.id, "two"), pending(b.id, "one")]));
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/submission?client_id=one")
    ? Response.json({ session_id: a.id, client_request_id: "one", operation: "message",
      accepted: true, request_id: "first", execution: { state: "done", delivery_state: "confirmed" } })
    : Response.json([])));
  mount();
  edit("Temporary");
  const current = mode === "clear" ? "" : "Old opening";
  edit(current);
  confirmIdentity();
  expect(box()).toHaveValue(current);
  const actions = screen.getAllByRole("button", { name: retryOpening });
  expect(actions).toHaveLength(2);
  fireEvent.click(actions[0]);
  await waitFor(() => expect(screen.getAllByRole("button", { name: retryOpening })).toHaveLength(1));
  expect(box()).toHaveValue(current);
  expect(sessionStorage.getItem(saved)).toBe(current || null);
  expect(JSON.parse(sessionStorage.getItem(openings)!)).toEqual([
    { ...pending(a.id, "two"), originalDraft: false }, { ...pending(b.id, "one"), originalDraft: false },
  ]);
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  expect(screen.getByRole("button", { name: retryOpening })).toBeVisible();
});

it.each([false, true].flatMap(early => [false, true].map(empty => ({ early, empty }))))(
  "merges a file-only opening before identity (early: $early, empty: $empty)", async ({ early, empty }) => {
    const source = { session_id: b.id, revision: "a".repeat(64) };
    useSessionStore.setState({ sessions: [{ ...a, handoff_source: source, fork_prefilled_prompt: "Previous suggestion" }, b] });
    if (!empty) {
      sessionStorage.setItem(saved, "Independent saved text");
      sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "old")]));
    }
    vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/attachments")
      ? Response.json({ id: "new-file", name: "new.txt" }) : Response.json([])));
    const result = deferred<{ accepted: true; requestId: string }>();
    const view = mount(vi.fn(() => result.promise));
    pickFile();
    const send = screen.getByRole("button", { name: "Send message" });
    await waitFor(() => expect(send).toBeEnabled());
    fireEvent.click(send);
    await waitFor(() => expect(view.sendMessage).toHaveBeenCalledOnce());
    const id = view.sendMessage.mock.calls[0][4];
    if (early) await act(async () => result.resolve({ accepted: true, requestId: "fresh" }));
    confirmIdentity();
    const expected = empty ? "" : "Independent saved text";
    expect(box()).toHaveValue(expected);
    expect(sessionStorage.getItem(saved)).toBe(expected || null);
    const receipts = JSON.parse(sessionStorage.getItem(openings)!);
    if (!empty) expect(receipts).toContainEqual({ ...pending(a.id, "old"), originalDraft: false });
    if (!early) {
      expect(receipts).toContainEqual(expect.objectContaining({ clientId: id, fileIds: ["new-file"] }));
      await act(async () => result.resolve({ accepted: true, requestId: "fresh" }));
    }
    expect(box()).toHaveValue(expected);
    expect(screen.queryByText("new.txt")).toBeNull();
    expect(sessionStorage.getItem(openings) ?? "").not.toContain(id);
});

it.each([
  { via: "direct", early: true, empty: false },
  { via: "GET", early: true, empty: false },
  { via: "direct", early: false, empty: false },
  { via: "direct", early: true, empty: true },
  { via: "GET", early: false, empty: true },
])("separates file-only withdrawal from restored text ($via, early: $early, empty: $empty)", async ({ via, early, empty }) => {
  const source = { session_id: b.id, revision: "a".repeat(64) };
  useSessionStore.setState({ sessions: [{ ...a, handoff_source: source }, b] });
  if (!empty) sessionStorage.setItem(saved, "Independent text");
  const execution = { state: "withdrawn", delivery_state: "none", recoverable_input: true,
    state_version: 2, execution_owner_request_id: "first" } as const;
  const result = deferred<{ accepted: true; requestId: string; clientRequestId: string; execution: typeof execution }>();
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>();
  if (via === "GET") send.mockResolvedValueOnce({ accepted: false, state: "unknown" });
  else send.mockReturnValueOnce(result.promise);
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/attachments")
    ? Response.json({ id: "upload", name: "new.txt" }) : url.includes("/submission?client_id=")
    ? Response.json({ session_id: a.id, client_request_id: send.mock.calls[0][4], operation: "message",
      accepted: true, request_id: "first", execution }) : Response.json([])));
  mount(send);
  const submit = async () => {
    const button = screen.getByRole("button", { name: "Send message" });
    await waitFor(() => expect(button).toBeEnabled());
    await act(async () => fireEvent.click(button));
  };
  pickFile();
  await submit();
  const clientId = send.mock.calls[0][4]!;
  if (!early) confirmIdentity();
  if (via === "GET") await act(async () => fireEvent.click(screen.getByRole("button", { name: retryOpening })));
  else await act(async () => result.resolve({ accepted: true, requestId: "first", clientRequestId: clientId, execution }));
  fireEvent.click(screen.getByRole("button", { name: "Remove new.txt" }));
  if (early) confirmIdentity();
  expect(box()).toHaveValue(empty ? "" : "Independent text");
  if (empty) {
    expect(screen.getByText(/Re-attach 1 file/)).toBeVisible();
    pickFile();
  } else expect(screen.queryByText(/Re-attach/)).toBeNull();
  await submit();
  expect(send).toHaveBeenCalledTimes(2);
  expect(send.mock.calls[1][2]).toEqual(empty ? ["upload"] : undefined);
  expect(send.mock.calls[1][5]).toBe(empty ? clientId : undefined);
});

it("keeps files selected before identity when checking a saved opening", async () => {
  sessionStorage.setItem(saved, "Old opening");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "old")]));
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/attachments")
    ? Response.json({ id: "new-file", name: "new.txt" }) : url.endsWith("/submission?client_id=old")
    ? Response.json({ session_id: a.id, client_request_id: "old", operation: "message",
      accepted: true, request_id: "first", execution: { state: "done", delivery_state: "confirmed" } })
    : Response.json([])));
  mount();
  pickFile();
  confirmIdentity();
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  await waitFor(() => expect(sessionStorage.getItem(openings)).toBeNull());
  expect(screen.getByText("new.txt")).toBeVisible();
  expect(box()).toHaveValue("Old opening");
});

const withdrawnOpening = () => Response.json({ session_id: a.id, client_request_id: "original", operation: "message",
  accepted: true, request_id: "first", execution: { state: "withdrawn", delivery_state: "none", recoverable_input: true } });

it.each(["Old opening", ""])("requires the original file after a withdrawn opening reload (%j)", async text => {
  sessionStorage.setItem(saved, text);
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original", text)]));
  const source = { session_id: b.id, revision: "a".repeat(64) };
  useSessionStore.setState({ sessions: [{ ...a, handoff_source: source, fork_prefilled_prompt: "Initial suggestion" }, b] });
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/attachments")
    ? Response.json({ id: "replacement", name: "new.txt" }) : url.endsWith("/submission?client_id=original")
    ? withdrawnOpening() : Response.json([])));
  confirmIdentity();
  const view = mount();
  expect(box()).toHaveValue(text);
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  await waitFor(() => expect(sessionStorage.getItem(openings)).toBeNull());
  expect(screen.getByText(/Re-attach 1 file/)).toBeVisible();
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(view.sendMessage).not.toHaveBeenCalled();
  pickFile();
  const send = screen.getByRole("button", { name: "Send message" });
  await waitFor(() => expect(send).toBeEnabled());
  fireEvent.click(send);
  await waitFor(() => expect(view.sendMessage).toHaveBeenCalledOnce());
  expect(view.sendMessage.mock.calls[0][2]).toEqual(["replacement"]);
  expect(view.sendMessage.mock.calls[0][5]).toBe("original");
});

it("keeps a background withdrawal checkable until its composer can require the original attachment", async () => {
  sessionStorage.setItem(saved, "Old opening");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original")]));
  const lookup = deferred<Response>();
  let checks = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/submission?client_id=original")
    ? ++checks === 1 ? lookup.promise : withdrawnOpening() : Response.json([])));
  confirmIdentity();
  const view = mount();
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  await act(async () => lookup.resolve(withdrawnOpening()));
  expect(screen.queryByText(/Re-attach/)).toBeNull();
  act(() => useSessionStore.setState({ activeSessionId: a.id }));
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(view.sendMessage).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  expect(await screen.findByText(/Re-attach 1 file/)).toBeVisible();
  expect(box()).toHaveValue("Old opening");
});

it.each(["delete", "delete first", "return"])("retires a background recovery when a new shared draft replaces it (%s)", async action => {
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original", "")]));
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/submission?client_id=original")
    ? withdrawnOpening() : Response.json([])));
  confirmIdentity();
  const view = mount();
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  expect(await screen.findByText(/Re-attach 1 file/)).toBeVisible();
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  if (action === "delete first") {
    act(() => { sessions.remove(a.id); });
    expect(screen.queryByText(/Re-attach/)).toBeNull();
  }
  edit("Unrelated message");
  if (action === "delete") act(() => { sessions.remove(a.id); });
  if (action === "return") act(() => useSessionStore.setState({ activeSessionId: a.id }));
  expect(box()).toHaveValue("Unrelated message");
  expect(screen.queryByText(/Re-attach/)).toBeNull();
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(view.sendMessage).toHaveBeenCalledWith(action === "return" ? a.id : b.id, "Unrelated message",
    undefined, undefined, expect.any(String), undefined, a.backend);
});

it.each(["direct", "GET"])("retires the retry after %s acceptance without consuming the next edit", async via => {
  sessionStorage.setItem(saved, "Old opening");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original")]));
  const source = { session_id: b.id, revision: "a".repeat(64) };
  useSessionStore.setState({ sessions: [{ ...a, handoff_source: source }, b] });
  const direct = deferred<{ accepted: true; requestId: string }>();
  const status = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/attachments")
    ? Response.json({ id: "replacement", name: "new.txt" }) : url.endsWith("/submission?client_id=original")
    ? withdrawnOpening() : url.includes("/submission?client_id=") ? status.promise : Response.json([])));
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>();
  if (via === "GET") send.mockResolvedValueOnce({ accepted: false, state: "unknown" });
  else send.mockReturnValueOnce(direct.promise);
  confirmIdentity();
  mount(send);
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  expect(await screen.findByText(/Re-attach 1 file/)).toBeVisible();
  pickFile();
  const button = screen.getByRole("button", { name: "Send message" });
  await waitFor(() => expect(button).toBeEnabled());
  fireEvent.click(button);
  await waitFor(() => expect(send).toHaveBeenCalledOnce());
  expect(send.mock.calls[0][5]).toBe("original");
  if (via === "GET") fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  edit("Next edit");
  fireEvent.click(screen.getByRole("button", { name: "Remove new.txt" }));
  if (via === "GET") await act(async () => status.resolve(Response.json({ session_id: a.id,
    client_request_id: send.mock.calls[0][4], operation: "message", accepted: true, request_id: "next",
    execution: { state: "done", delivery_state: "confirmed" } })));
  else await act(async () => direct.resolve({ accepted: true, requestId: "next" }));
  act(() => useSessionStore.setState({ sessions: [a, b] }));
  expect(box()).toHaveValue("Next edit");
  expect(screen.queryByText(/Re-attach/)).toBeNull();
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(send).toHaveBeenLastCalledWith(a.id, "Next edit", undefined, undefined, expect.any(String), undefined, a.backend);
});

it("only the latest opening owns the shared text and re-uploaded File across sessions", async () => {
  const source = { session_id: "origin", revision: "a".repeat(64) };
  useSessionStore.setState({ sessions: [{ ...a, handoff_source: source }, { ...b, handoff_source: source }] });
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/attachments")
    ? Response.json({ id: url.includes(a.id) ? "file-a" : "file-b", name: "new.txt" }) : Response.json([])));
  const first = deferred<{ accepted: true; requestId: string }>();
  const second = deferred<{ accepted: true; requestId: string }>();
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>()
    .mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
  confirmIdentity();
  mount(send);
  edit("Shared opening");
  pickFile();
  for (const [session, file] of [[a.id, "file-a"], [b.id, "file-b"]]) {
    act(() => useSessionStore.setState({ activeSessionId: session }));
    const button = screen.getByRole("button", { name: "Send message" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await waitFor(() => expect(send.mock.calls.at(-1)?.[2]).toEqual([file]));
  }
  await act(async () => first.resolve({ accepted: true, requestId: "first" }));
  expect(box()).toHaveValue("Shared opening");
  expect(screen.getByText("new.txt")).toBeVisible();
  await act(async () => second.resolve({ accepted: true, requestId: "second" }));
  expect(box()).toHaveValue("");
  expect(screen.queryByText("new.txt")).toBeNull();
  expect(sessionStorage.getItem(openings)).toBeNull();
});

it("keeps an edited handoff draft after a stale source refusal and uses only an explicitly reviewed revision", async () => {
  const source = { session_id: b.id, request_id: "earlier", attempt_id: "attempt", revision: "a".repeat(64) };
  const renewed = { ...source, revision: "b".repeat(64) };
  useSessionStore.setState({ sessions: [{ ...a, handoff_source: source, fork_prefilled_prompt: "Saved handoff",
    acp_history_unverified: ["earlier-input"] }, b] });
  vi.stubGlobal("fetch", vi.fn(async (url: unknown) => String(url).includes("/handoff-draft")
    ? Response.json({ source: renewed, working_dir: a.working_dir, prompt: "New evidence to review",
      acp_history_unverified: ["remaining-input"] })
    : Response.json([])));
  const first = deferred<{ accepted: false; code: string; message: string }>();
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>().mockReturnValueOnce(first.promise)
    .mockResolvedValueOnce({ accepted: true, requestId: "new-request" });
  confirmIdentity();
  const view = mount(send);
  expect(box()).toHaveValue("Saved handoff");
  expect(screen.getByText("Antigravity history installation is unverified for 1 input.")).toBeVisible();
  expect(screen.getByText("earlier-input")).toBeVisible();
  edit("My edits to the handoff");
  fireEvent.keyDown(box(), { key: "Enter" });
  await waitFor(() => expect(send).toHaveBeenCalledOnce());
  expect(send.mock.calls[0][7]).toEqual(source);
  expect(sessionStorage.getItem(saved)).toBe("My edits to the handoff");
  await act(async () => first.resolve({ accepted: false, code: "handoff_source_changed", message: "Review the changed source" }));
  expect(await screen.findByText("Review the changed source")).toBeVisible();
  expect(box()).toHaveValue("My edits to the handoff");
  view.unmount();
  mount(send);
  fireEvent.click(screen.getByRole("button", { name: "Review handoff source" }));
  expect(await screen.findByText("New evidence to review")).toBeVisible();
  expect(send).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole("button", { name: "Use this reviewed source" }));
  expect(screen.queryByText("earlier-input")).toBeNull();
  expect(screen.getByText("remaining-input")).toBeVisible();
  expect(box()).toHaveValue("My edits to the handoff");
  fireEvent.click(screen.getByRole("button", { name: "Insert saved handoff draft" }));
  expect(box()).toHaveValue("My edits to the handoff\n\nNew evidence to review");
  fireEvent.keyDown(box(), { key: "Enter" });
  await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
  expect(send.mock.calls[1][1]).toBe("My edits to the handoff\n\nNew evidence to review");
  expect(send.mock.calls[1][7]).toEqual(renewed);
  await waitFor(() => expect(box()).toHaveValue(""));
});

it("can insert the handoff when an earlier shared draft already occupies the editor", () => {
  const source = { session_id: b.id, revision: "a".repeat(64) };
  useSessionStore.setState({ sessions: [{ ...a, handoff_source: source, fork_prefilled_prompt: "Saved handoff" }, b] });
  sessionStorage.setItem(saved, "Earlier draft");
  confirmIdentity();
  const { sendMessage } = mount();
  expect(box()).toHaveValue("Earlier draft");
  fireEvent.click(screen.getByRole("button", { name: "Insert saved handoff draft" }));
  expect(box()).toHaveValue("Earlier draft\n\nSaved handoff");
  expect(sendMessage).not.toHaveBeenCalled();
});

it.each([false, true])("confirms a lost opening by its original identity after metadata refresh (newer edit: %s)", async (newer) => {
  const source = { session_id: b.id, revision: "a".repeat(64) };
  useSessionStore.setState({ sessions: [{ ...a, handoff_source: source }, b] });
  const close = deferred<Response>();
  const fetch = vi.fn((url: unknown) => String(url).includes("/submission?client_id=") ? close.promise : Promise.resolve(Response.json([])));
  vi.stubGlobal("fetch", fetch);
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>().mockResolvedValue({ accepted: false, state: "unknown" });
  confirmIdentity();
  const view = mount(send);
  edit("My handoff");
  fireEvent.keyDown(box(), { key: "Enter" });
  await screen.findByRole("button", { name: "Retry admission confirmation" });
  const original = send.mock.calls[0][4];
  act(() => useSessionStore.setState({ sessions: [a, b] }));
  view.unmount();
  mount(send);
  fireEvent.keyDown(box(), { key: "Enter" });
  await waitFor(() => expect(screen.getByRole("button", { name: "Retry admission confirmation" })).toBeVisible());
  expect(send).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole("button", { name: "Retry admission confirmation" }));
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => String(url).endsWith(`/submission?client_id=${original}`))).toBe(true));
  if (newer) edit("My next instruction");
  await act(async () => close.resolve(Response.json({ session_id: a.id, client_request_id: original, operation: "message",
    accepted: true, request_id: "confirmed-opening", execution: { state: "done", delivery_state: "confirmed" } })));
  expect(box()).toHaveValue(newer ? "My next instruction" : "");
  expect(screen.queryByRole("button", { name: "Retry admission confirmation" })).toBeNull();
});

it.each(["direct", "GET"].flatMap((transport) => [false, true].map((newer) => ({ transport, newer }))))(
  "settles the original opening across a session switch via $transport (newer edit: $newer)", async ({ transport, newer }) => {
    const source = { session_id: b.id, revision: "a".repeat(64) };
    useSessionStore.setState({ sessions: [{ ...a, handoff_source: source }, b] });
    const direct = deferred<{ accepted: true; requestId: string }>();
    const lookup = deferred<Response>();
    const fetch = vi.fn((url: unknown) => String(url).includes("/submission?client_id=") ? lookup.promise : Promise.resolve(Response.json([])));
    vi.stubGlobal("fetch", fetch);
    const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>();
    if (transport === "GET") send.mockResolvedValueOnce({ accepted: false, state: "unknown" });
    else send.mockReturnValueOnce(direct.promise);
    confirmIdentity();
    mount(send);
    edit("Original opening");
    fireEvent.keyDown(box(), { key: "Enter" });
    await waitFor(() => expect(send).toHaveBeenCalledOnce());
    const clientId = send.mock.calls[0][4];
    if (transport === "GET") {
      fireEvent.click(screen.getByRole("button", { name: "Retry admission confirmation" }));
      await waitFor(() => expect(fetch.mock.calls.some(([url]) => String(url).endsWith(`/submission?client_id=${clientId}`))).toBe(true));
    }
    act(() => useSessionStore.setState({ activeSessionId: b.id }));
    if (newer) edit("New edit while visiting B");
    if (transport === "GET") await act(async () => lookup.resolve(Response.json({ session_id: a.id,
      client_request_id: clientId, operation: "message", accepted: true, request_id: "opening", execution: { state: "done" } })));
    else await act(async () => direct.resolve({ accepted: true, requestId: "opening" }));
    act(() => useSessionStore.setState({ activeSessionId: a.id, sessions: [a, b] }));
    expect(box()).toHaveValue(newer ? "New edit while visiting B" : "");
    if (!newer) fireEvent.keyDown(box(), { key: "Enter" });
    expect(send).toHaveBeenCalledOnce();
  },
);

it.each(["closed", "accepted", "unavailable", "missing_operation", "unproven", "lost_close_reply"])("resolves a missing opening under its original ID (%s)", async (result) => {
  const source = { session_id: b.id, revision: "a".repeat(64) };
  const reviewed = { ...source, revision: "b".repeat(64) };
  useSessionStore.setState({ sessions: [{ ...a, handoff_source: source }, b] });
  let admit = false;
  let sealed = false;
  const fetch = vi.fn(async (url: unknown, init?: RequestInit) => {
    if (String(url).includes("?client_id=")) {
      const identity = { session_id: a.id, client_request_id: send.mock.calls[0][4], operation: "message", request_id: "original" };
      const closed = { ...identity, accepted: false, code: "handoff_admission_closed",
        message: "The original submission is closed.", execution: { state: "withdrawn", delivery_state: "none" } };
      if (init?.method === "POST" && String(url).includes("/submission/close-handoff?")) {
        if (result === "unavailable") return Response.json({}, { status: 404 });
        if (result === "lost_close_reply") { sealed = true; throw new Error("Connection lost"); }
        if (result === "missing_operation") return Response.json({ ...closed, operation: undefined });
        if (result === "unproven") return Response.json({ ...closed, execution: { state: "withdrawn", delivery_state: "unknown" } });
        if (result === "closed") return Response.json(closed);
        return Response.json({ ...identity, accepted: true, execution: { state: "done", delivery_state: "confirmed" } });
      }
      if (sealed) return Response.json(closed);
      if (!admit) return Response.json({}, { status: 404 });
      return Response.json({ ...identity, accepted: true, execution: { state: "done", delivery_state: "confirmed" } });
    }
    if (String(url).includes("/handoff-draft")) return Response.json({ source: reviewed, working_dir: a.working_dir, prompt: "Updated evidence" });
    return Response.json([]);
  });
  vi.stubGlobal("fetch", fetch);
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>()
    .mockResolvedValueOnce({ accepted: false, state: "unknown" })
    .mockResolvedValueOnce({ accepted: true, requestId: "next" });
  confirmIdentity();
  mount(send);
  edit("My opening edit");
  fireEvent.keyDown(box(), { key: "Enter" });
  await waitFor(() => expect(send).toHaveBeenCalledOnce());
  fireEvent.click(screen.getByRole("button", { name: "Retry admission confirmation" }));
  const close = await screen.findByRole("button", { name: "Close original submission" });
  expect(send).toHaveBeenCalledOnce();
  if (result === "unavailable" || result === "accepted") {
    act(() => useSessionStore.setState({ sessions: [b], archivedSessions: [{ ...a, archived: true }] }));
  }
  fireEvent.click(close);
  const original = send.mock.calls[0][4];
  await waitFor(() => expect(fetch.mock.calls.some(([url, init]) => init?.method === "POST" &&
    String(url).endsWith(`/submission/close-handoff?client_id=${original}`))).toBe(true));
  expect(send).toHaveBeenCalledOnce();
  if (result === "unproven") {
    expect(await screen.findByText(/Delivery is still unconfirmed/)).toBeVisible();
    expect(box()).toHaveValue("My opening edit");
    fireEvent.keyDown(box(), { key: "Enter" });
    expect(send).toHaveBeenCalledOnce();
  } else if (result === "unavailable" || result === "missing_operation") {
    expect(await screen.findByText(result === "unavailable" ? "Submission confirmation failed (404)."
      : "The receipt does not identify the original submission.")).toBeVisible();
    act(() => useSessionStore.setState({ sessions: [a, b], archivedSessions: [] }));
    act(() => useSessionStore.setState({ sessions: [a, b] }));
    expect(box()).toHaveValue("My opening edit");
    fireEvent.keyDown(box(), { key: "Enter" });
    expect(send).toHaveBeenCalledOnce();
    admit = true;
    fireEvent.click(await screen.findByRole("button", { name: "Retry admission confirmation" }));
    await waitFor(() => expect(box()).toHaveValue(""));
    expect(send).toHaveBeenCalledOnce();
  } else if (result === "accepted") {
    act(() => useSessionStore.setState({ sessions: [a, b], archivedSessions: [] }));
    await waitFor(() => expect(box()).toHaveValue(""));
    fireEvent.keyDown(box(), { key: "Enter" });
    expect(send).toHaveBeenCalledOnce();
  } else {
    if (result === "lost_close_reply") {
      expect(await screen.findByText("Connection lost")).toBeVisible();
      fireEvent.keyDown(box(), { key: "Enter" });
      expect(send).toHaveBeenCalledOnce();
      fireEvent.click(screen.getByRole("button", { name: "Retry admission confirmation" }));
    }
    expect(await screen.findByText("The original submission is closed.")).toBeVisible();
    expect(box()).toHaveValue("My opening edit");
    fireEvent.click(screen.getByRole("button", { name: "Review handoff source" }));
    expect(await screen.findByText("Updated evidence")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Use this reviewed source" }));
    fireEvent.keyDown(box(), { key: "Enter" });
    await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
    expect(send.mock.calls[1][4]).not.toBe(original);
    expect(send.mock.calls[1][7]).toEqual(reviewed);
  }
});

it("restores a later rejected opening after remount and sends it only with the explicitly reviewed source", async () => {
  const source = { session_id: b.id, request_id: "earlier", attempt_id: "attempt", revision: "a".repeat(64) };
  const renewed = { ...source, revision: "b".repeat(64) };
  useSessionStore.setState({ sessions: [{ ...a, handoff_source: source }, b] });
  vi.stubGlobal("fetch", vi.fn(async (url: unknown) => String(url).includes("/handoff-draft?")
    ? Response.json({ source: renewed, working_dir: a.working_dir, prompt: "Updated saved evidence" })
    : Response.json([])));
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>()
    .mockResolvedValueOnce({ accepted: true, requestId: "opening" })
    .mockResolvedValueOnce({ accepted: true, requestId: "retry" });
  confirmIdentity();
  const previous = mount(send);
  edit("My reviewed text");
  fireEvent.keyDown(box(), { key: "Enter" });
  await waitFor(() => expect(box()).toHaveValue(""));
  const clientId = send.mock.calls[0][4];
  previous.unmount();
  useSessionStore.getState().setMessages(a.id, [{ role: "system", type: "result", seq: 4,
    content: { kind: "outcome", operation: "message", status: "failed", request_id: "opening", code: "handoff_source_changed",
      message: "Review the source", recovery: {} },
    tool_input: { rejected_input: { content: "My reviewed text", attachment_ids: [], client_request_id: clientId } } }]);
  mount(send);
  const browse = screen.queryByRole("button", { name: "Browse loaded content" });
  if (browse) fireEvent.click(browse);
  fireEvent.click(await screen.findByRole("button", { name: "Restore draft" }));
  expect(box()).toHaveValue("My reviewed text");
  fireEvent.click(screen.getByRole("button", { name: "Review handoff source" }));
  expect(await screen.findByText("Updated saved evidence")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Use this reviewed source" }));
  expect(send).toHaveBeenCalledOnce();
  fireEvent.keyDown(box(), { key: "Enter" });
  await waitFor(() => expect(send).toHaveBeenCalledTimes(2));
  expect(send.mock.calls[1][1]).toBe("My reviewed text");
  expect(send.mock.calls[1][5]).toBe(clientId);
  expect(send.mock.calls[1][7]).toEqual(renewed);
});

it("ends history on every session change while preserving the shared draft", () => {
  useSessionStore.setState({ messages: { [a.id]: [prompt(0, "A first"), prompt(1, "A second"), prompt(2, "A third")],
    [b.id]: [prompt(0, "B only")] } });
  mount();
  edit("Unsent draft");
  arrow("ArrowUp");
  expect(box()).toHaveValue("A third");
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  arrow("ArrowUp");
  expect(box()).toHaveValue("B only");
  arrow("ArrowDown");
  expect(box()).toHaveValue("A third");
  act(() => useSessionStore.setState({ activeSessionId: a.id }));
  arrow("ArrowDown");
  expect(box()).toHaveValue("A third");
  arrow("ArrowUp");
  expect(box()).toHaveValue("A third");
  arrow("ArrowDown");
  expect(box()).toHaveValue("A third");
});

it("follows the selected message across insertion, and retires a missing candidate permanently", () => {
  const rows = [prompt(1, "First"), prompt(2, "Second"), prompt(3, "Third")];
  useSessionStore.setState({ messages: { [a.id]: rows } });
  mount();
  edit("Original draft");
  arrow("ArrowUp");
  arrow("ArrowUp");
  expect(box()).toHaveValue("Second");
  act(() => useSessionStore.setState({ messages: { [a.id]: [prompt(0, "Earlier"), ...rows.map(row => ({ ...row }))] } }));
  arrow("ArrowUp");
  expect(box()).toHaveValue("First");
  arrow("ArrowDown");
  arrow("ArrowDown");
  arrow("ArrowDown");
  expect(box()).toHaveValue("Original draft");
  arrow("ArrowUp");
  act(() => useSessionStore.setState({ messages: { [a.id]: [] } }));
  arrow("ArrowUp");
  expect(box()).toHaveValue("Third");
  act(() => useSessionStore.setState({ messages: { [a.id]: rows } }));
  arrow("ArrowDown");
  expect(box()).toHaveValue("Third");
});

it("restores one shared unsent text after identity confirmation and component remount without sending", () => {
  sessionStorage.setItem(saved, "Saved before refresh 中文");
  const view = mount();
  expect(box()).toHaveValue("");
  confirmIdentity();
  expect(box()).toHaveValue("Saved before refresh 中文");
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  expect(box()).toHaveValue("Saved before refresh 中文");
  edit("Latest shared edit");
  expect(sessionStorage.getItem(saved)).toBe("Latest shared edit");
  view.unmount();
  const next = mount();
  expect(box()).toHaveValue("Latest shared edit");
  expect(next.sendMessage).not.toHaveBeenCalled();
  expect(view.sendMessage).not.toHaveBeenCalled();
});

it.each([false, true])("remount never revives a consumed compact command, preserving later edits=%s", async newer => {
  confirmIdentity();
  const reply = deferred<Response>();
  const transport = vi.fn((_url: unknown, init?: RequestInit) => init?.method === "POST" ? reply.promise : Promise.resolve(Response.json([])));
  vi.stubGlobal("fetch", transport);
  const view = mount();
  edit("/compact");
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  expect(sessionStorage.getItem(saved)).toBeNull();
  expect(box()).toHaveValue("/compact");
  if (newer) edit("New unsent text");
  view.unmount();
  mount();
  expect(box()).toHaveValue(newer ? "New unsent text" : "");
  const [, request] = transport.mock.calls.find(([, init]) => init?.method === "POST")!;
  await act(async () => reply.resolve(Response.json({ accepted: true, operation: "compact", session_id: a.id,
    client_request_id: JSON.parse(String(request!.body)).client_request_id })));
  expect(box()).toHaveValue(newer ? "New unsent text" : "");
  expect(transport.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  expect(view.sendMessage).not.toHaveBeenCalled();
});

it.each([false, true])("forgets every deleted opening without a mounted editor (identity known: %s)", known => {
  const keep = { ...pending(b.id, "same", "Keep B"), originalDraft: false };
  sessionStorage.setItem(saved, "Delete shared");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "same"), pending(a.id, "second"), keep]));
  if (known) { confirmIdentity(); mount().unmount(); }
  act(() => { sessions.remove(a.id); });
  expect(sessionStorage.getItem(saved)).toBeNull();
  expect(JSON.parse(sessionStorage.getItem(openings)!)).toEqual([keep]);
  if (!known) confirmIdentity();
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  mount();
  expect(box()).toHaveValue("");
  expect(screen.getByRole("button", { name: retryOpening })).toBeVisible();
  expect(JSON.parse(sessionStorage.getItem(openings)!)).toEqual([keep]);
});

it.each([404, 200])("only confirmed deletion drops background openings and retires a late GET (%s)", async status => {
  const lookup = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) =>
    url.endsWith("/submission?client_id=same") ? lookup.promise : init?.method === "DELETE" ? new Response(null, { status: 500 })
    : url.includes("/presence") ? Response.json({ archived: true, deletion_pending: false }) : Response.json([])));
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "same"), pending(b.id, "same")]));
  confirmIdentity();
  mount();
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  act(() => { useSessionStore.setState({ activeSessionId: b.id }); sessions.archive(a.id); });
  edit("My new shared draft");
  await act(async () => { expect(await sessions.deleteArchived(a)).toBe("retry"); });
  expect(JSON.parse(sessionStorage.getItem(openings)!)).toHaveLength(2);
  act(() => { sessions.remove(a.id); });
  await act(async () => lookup.resolve(Response.json({ session_id: a.id, client_request_id: "same", operation: "message",
    accepted: true, request_id: "accepted", execution: { state: "done", delivery_state: "confirmed" } }, { status })));
  expect(screen.queryByRole("button", { name: "Close original submission" })).toBeNull();
  expect(screen.getByRole("button", { name: retryOpening })).toBeEnabled();
  expect(JSON.parse(sessionStorage.getItem(openings)!)).toEqual([{ ...pending(b.id, "same"), originalDraft: false }]);
  expect(sessionStorage.getItem(saved)).toBe("My new shared draft");
});

it.each([false, true])("confirmed current-session deletion clears the shared version even while unmounted=%s", unmounted => {
  confirmIdentity();
  const view = mount();
  edit("Delete with this conversation");
  if (unmounted) view.unmount();
  act(() => { sessions.remove(a.id); });
  expect(sessionStorage.getItem(saved)).toBeNull();
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  if (unmounted) mount();
  expect(box()).toHaveValue("");
  edit("Can still edit after deletion");
  expect(box()).toHaveValue("Can still edit after deletion");
  expect(sessionStorage.getItem(saved)).toBe("Can still edit after deletion");
});

it.each(["saved", "edited", "cleared", "empty"])("fork prefill waits for identity and respects %s shared text", mode => {
  if (mode === "saved") sessionStorage.setItem(saved, "Saved newer fork edit");
  act(() => useSessionStore.setState({ sessions: [{ ...a, fork_prefilled_prompt: "Original fork prompt" }, b] }));
  const view = mount();
  expect(box()).toHaveValue("");
  if (mode === "edited") edit("Typed before identity");
  if (mode === "cleared") { edit("Typed before identity"); edit(""); }
  confirmIdentity();
  const expected = mode === "saved" ? "Saved newer fork edit" : mode === "edited" ? "Typed before identity" : mode === "cleared" ? "" : "Original fork prompt";
  expect(box()).toHaveValue(expected);
  expect(sessionStorage.getItem(saved)).toBe(expected || null);
  view.unmount(); mount();
  expect(box()).toHaveValue(expected);
  expect(view.sendMessage).not.toHaveBeenCalled();
});

it("prefills a newly selected fork after an earlier ordinary message consumed the shared draft", () => {
  confirmIdentity(); const view = mount();
  edit("An earlier message");
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  expect(box()).toHaveValue("");
  act(() => useSessionStore.setState({ activeSessionId: b.id, sessions: [a, { ...b, fork_prefilled_prompt: "Rewound message" }] }));
  expect(box()).toHaveValue("Rewound message");
  expect(sessionStorage.getItem(saved)).toBe("Rewound message");
  expect(view.sendMessage).toHaveBeenCalledOnce();
});

it("does not overwrite a deliberate clear while fork metadata is still arriving", () => {
  confirmIdentity(); mount();
  edit("New input while opening"); edit("");
  act(() => useSessionStore.setState({ sessions: [{ ...a, fork_prefilled_prompt: "Late old prompt" }, b] }));
  expect(box()).toHaveValue("");
  expect(sessionStorage.getItem(saved)).toBeNull();
});

it("consumes a message synchronously and never clears a newer draft on its unknown receipt", async () => {
  confirmIdentity();
  const receipt = deferred<{ accepted: false; state: "unknown"; clientRequestId: string }>();
  const view = mount(vi.fn(() => receipt.promise));
  edit("Original message");
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  expect(sessionStorage.getItem(saved)).toBeNull();
  edit("New unsent question");
  await act(async () => receipt.resolve({ accepted: false, state: "unknown", clientRequestId: "original-id" }));
  expect(box()).toHaveValue("New unsent question");
  expect(sessionStorage.getItem(saved)).toBe("New unsent question");
  expect(screen.getByRole("button", { name: "Retry admission confirmation" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Restore draft" })).toBeDisabled();
  expect(view.sendMessage).toHaveBeenCalledOnce();
  edit("");
  expect(sessionStorage.getItem(saved)).toBeNull();
  view.unmount(); mount();
  expect(box()).toHaveValue("");
  expect(screen.queryByRole("button", { name: "Retry admission confirmation" })).toBeNull();
});

it("keeps the shared draft on archive and deletion of another session", () => {
  confirmIdentity(); mount(); edit("Keep shared draft");
  act(() => { sessions.archive(a.id); sessions.remove(b.id); });
  expect(sessionStorage.getItem(saved)).toBe("Keep shared draft");
  act(() => useSessionStore.setState({ sessions: [{ ...b, id: "next-chat" }], activeSessionId: "next-chat" }));
  expect(box()).toHaveValue("Keep shared draft");
});

it("clears the old account's saved scope and cannot revive it across account ABA", () => {
  confirmIdentity(); mount(); edit("Private account A");
  act(() => {
    useSessionStore.getState().setToken("different-owner");
    useSessionStore.getState().setIdentity({ user_id: "other-owner", label: "Other", is_admin: false });
    useSessionStore.setState({ activeSessionId: b.id, sessions: [b] });
  });
  expect(sessionStorage.getItem(saved)).toBeNull();
  expect(box()).toHaveValue("");
  edit("Private account B");
  act(() => {
    useSessionStore.getState().setToken("chat-draft-test");
    useSessionStore.getState().setIdentity({ user_id: "chat-owner", label: "First", is_admin: false });
    useSessionStore.setState({ activeSessionId: a.id, sessions: [a] });
  });
  expect(box()).toHaveValue("");
  expect(Object.keys(sessionStorage).filter(key => key.startsWith("octopus.text-draft.v1:"))).toEqual([]);
});

it.each(["getItem", "setItem"] as const)("reports storage %s denial while preserving editing and explicit sending", method => {
  confirmIdentity();
  vi.spyOn(Storage.prototype, method).mockImplementation(() => { throw new DOMException("denied", "SecurityError"); });
  const view = mount();
  if (method === "getItem") expect(screen.getByText(/Text draft could not be saved/)).toBeVisible();
  edit("Still sendable");
  if (method === "setItem") expect(screen.getByText(/Text draft could not be saved/)).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  expect(view.sendMessage).toHaveBeenCalledExactlyOnceWith(a.id, "Still sendable", undefined, undefined, expect.any(String), undefined, a.backend);
  expect(box()).toHaveValue("");
});

it("keeps compact's original GET identity without clearing a newly edited version on confirmation", async () => {
  confirmIdentity();
  const requests: { url: string; method?: string }[] = [];
  let accepted = false;
  vi.stubGlobal("fetch", vi.fn(async (url: unknown, init?: RequestInit) => {
    const path = String(url);
    if (!path.includes("/submission") || (!init?.method && !path.includes("/submission?client_id="))) return Response.json([]);
    requests.push({ url: path, method: init?.method });
    if (init?.method === "POST") throw new TypeError("lost receipt");
    return accepted ? Response.json({ accepted: true, operation: "compact", session_id: a.id,
      client_request_id: new URL(path).searchParams.get("client_id") }) : new Response("Missing", { status: 404 });
  }));
  mount(); edit("/compact");
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  const confirm = await screen.findByRole("button", { name: "Retry admission confirmation" });
  expect(sessionStorage.getItem(saved)).toBeNull();
  expect(box()).toHaveValue("/compact");
  edit("New question"); edit("/compact"); // Even the same characters are a new version.
  accepted = true;
  fireEvent.click(confirm);
  await waitFor(() => expect(screen.queryByRole("button", { name: "Retry admission confirmation" })).toBeNull());
  expect(box()).toHaveValue("/compact");
  expect(sessionStorage.getItem(saved)).toBe("/compact");
  expect(requests.map(request => request.method)).toEqual(["POST", "GET", "GET"]);
  expect(requests[2].url).toBe(requests[1].url);
});
