import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { VirtuosoMockContext } from "react-virtuoso";
import { ChatView } from "./ChatView";
import { mockChatViewport } from "./chatViewport.test-support";
import { useSessionStore, type SessionInfo } from "../stores/sessionStore";
import { sessions } from "../lib/sessionList";
import { chatDraft } from "../lib/chatDraft";
import { decodeChat, encodeChat } from "../lib/chatSnapshot";
import { deferred } from "../test-support/deferred";

const a = { id: "draft-chat-a", name: "A", status: "idle", backend: "codex", created_at: "2026-11-08", working_dir: "/tmp" } as SessionInfo;
const b = { ...a, id: "draft-chat-b", name: "B" };
const saved = 'octopus.text-draft.v1:["chat-owner","chat","shared"]';
const openings = 'octopus.text-draft.v1:["chat-owner","opening-receipts","chat","shared"]';
const snapshotKey = 'octopus.text-draft.v1:["chat-owner","chat-snapshot","shared"]';
const lookupKey = 'octopus.text-draft.v1:["chat-owner","chat-lookups","shared"]';
const storedLookups = () => JSON.parse(sessionStorage.getItem(lookupKey) ?? "null");
const snapshot = () => JSON.parse(sessionStorage.getItem(snapshotKey) ?? "null");
const savedText = () => (decodeChat(sessionStorage.getItem(snapshotKey) ?? "null", sessionStorage.getItem(lookupKey))?.text ?? sessionStorage.getItem(saved)) || null;
const savedOpenings = () => snapshot()?.openings ?? JSON.parse(sessionStorage.getItem(openings) ?? "[]");
const pending = (sessionId: string, clientId: string, text = "Old opening") =>
  ({ sessionId, clientId, text, fileIds: ["original-file"], originalDraft: true });
const retryOpening = "Retry admission confirmation";
const pickFile = () => fireEvent.change(screen.getByTestId("attachment-file-input"), {
  target: { files: [new File(["new"], "new.txt", { type: "text/plain" })] },
});
const box = () => screen.getByRole<HTMLTextAreaElement>("textbox");
const edit = (value: string) => fireEvent.change(box(), { target: { value } });
const confirmIdentity = () => act(() => useSessionStore.getState().setIdentity({ user_id: "chat-owner", label: "Chat owner", is_admin: false }));
// Retire the page's in-memory records, carrying only the tab's stored values.
function reloadTab() {
  cleanup();
  const snapshot = Object.entries(sessionStorage);
  const { sessions, activeSessionId, setToken } = useSessionStore.getState();
  setToken("");
  setToken("chat-draft-test");
  useSessionStore.setState({ sessions, activeSessionId });
  for (const [key, value] of snapshot) sessionStorage.setItem(key, value);
}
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

it.each([false, true])("checks a stored recovery binding before offering to send it (eligible %s)", async eligible => {
  const clientId = "old:input";
  const recovery = { sessionId: a.id, clientId, requiredFiles: 0, opening: false };
  sessionStorage.setItem('octopus.text-draft.v1:["chat-owner","chat-snapshot","shared"]',
    JSON.stringify({ text: "Saved report", recovery, openings: [] }));
  const execution = { state: "withdrawn", recoverable_input: eligible, delivery_state: "none" };
  const summary = { client_request_id: clientId, request_id: "old", operation: "message", execution };
  const lookup = deferred<Response>();
  const detail = { ...summary, accepted: true, session_id: a.id,
    input: { kind: "message", content: "Saved report", attachment_ids: [], attachments: [] } };
  let dismissed = false;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/submissions")) return Response.json({ items: [{ ...summary, preview: "Report notice", attachment_count: 0 }] });
    if (url.endsWith(`/${a.id}/submission?client_id=old%3Ainput`)) return (await lookup.promise).clone();
    if (url.endsWith(`/${a.id}/submission/recovery?client_id=old%3Ainput`) && init?.method === "DELETE") {
      dismissed = true;
      return new Response(null, { status: 204 });
    }
    return Response.json([]);
  }));
  confirmIdentity();
  const { sendMessage } = mount();
  await screen.findByText("Report notice");
  expect(screen.queryByText(/Recovered draft/)).toBeNull();
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(sendMessage).not.toHaveBeenCalled();
  await act(async () => lookup.resolve(Response.json(detail)));
  if (eligible) {
    await screen.findByText(/Recovered draft/);
    fireEvent.keyDown(box(), { key: "Enter" });
    expect(sendMessage.mock.calls[0][5]).toBe(clientId);
    return;
  }
  expect(await screen.findByText(/This draft is read-only/)).toBeVisible();
  expect(screen.queryByText(/send it again|Recovered draft|Restore to input/)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Review saved input" }));
  await waitFor(() => expect(document.querySelector("pre")).toHaveTextContent("Saved report"));
  fireEvent.click(screen.getByRole("button", { name: "Dismiss notice" }));
  await waitFor(() => expect(screen.queryByText("Report notice")).toBeNull());
  expect(dismissed).toBe(true);
  expect(box()).toHaveValue("Saved report");
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(sendMessage).not.toHaveBeenCalled();
});
it.each([
  { change: "token", initiallyAllowed: false },
  { change: "token", initiallyAllowed: true },
  { change: "account", initiallyAllowed: false },
  { change: "account", initiallyAllowed: true },
])("rechecks a stored input after changing only the $change (already allowed: $initiallyAllowed)", async ({ change, initiallyAllowed }) => {
  const clientId = "stored-input";
  const recovery = { sessionId: a.id, clientId, requiredFiles: 0, opening: false };
  // Keep the binding itself stable so parsing a new object cannot trigger the check.
  const restore = () => chatDraft().store.setState({ text: "Stored input", recovery, storedRecovery: recovery });
  const reply = (allowed: boolean) => Response.json({
    accepted: true, operation: "message", session_id: a.id, client_request_id: clientId, request_id: "original",
    execution: { state: "withdrawn", recoverable_input: allowed, delivery_state: "none" },
  });
  const reads: string[] = [];
  const first = deferred<Response>(), second = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (!url.endsWith(`/${a.id}/submission?client_id=${clientId}`)) return Response.json([]);
    reads.push(new Headers(init?.headers).get("Authorization")!);
    return reads.length === 1 ? first.promise : second.promise;
  }));
  confirmIdentity();
  restore();
  const { sendMessage } = mount();
  await screen.findByText(/Checking the original input/);
  expect(reads).toEqual(["Bearer chat-draft-test"]);
  if (initiallyAllowed) {
    await act(async () => first.resolve(reply(true)));
    expect(screen.getByText(/Recovered draft/)).toBeVisible();
  }
  act(() => {
    useSessionStore.setState(state => change === "token" ? { token: "replacement" }
      : { accountGeneration: state.accountGeneration + 1 });
    restore();
  });
  expect(reads).toEqual(["Bearer chat-draft-test", change === "token" ? "Bearer replacement" : "Bearer chat-draft-test"]);
  expect(screen.getByText(/Checking the original input/)).toBeVisible();
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(sendMessage).not.toHaveBeenCalled();
  await act(async () => second.resolve(reply(false)));
  expect(screen.getByText(/This draft is read-only/)).toBeVisible();
  if (!initiallyAllowed) await act(async () => first.resolve(reply(true)));
  expect(screen.getByText(/This draft is read-only/)).toBeVisible();
  expect(box()).toHaveValue("Stored input");
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(sendMessage).not.toHaveBeenCalled();
});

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
  expect(savedText()).toBe(current || null);
  expect(savedOpenings()).toEqual([
    { ...pending(a.id, "two"), originalDraft: false }, { ...pending(b.id, "one"), originalDraft: false },
  ]);
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  expect(screen.getByRole("button", { name: retryOpening })).toBeVisible();
});

it.each([false, true].flatMap(early => [false, true].map(empty => ({ early, empty }))))(
  "merges a file-only opening before identity (early: $early, empty: $empty)", async ({ early, empty }) => {
    const source = { session_id: b.id, revision: "a".repeat(64) };
    useSessionStore.setState({ sessions: [{ ...a, handoff_source: source, fork_prefilled_prompt: "Previous suggestion" }, b] });
    if (!empty) sessionStorage.setItem(saved, "Independent saved text");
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
    expect(savedText()).toBe(expected || null);
    const receipts = savedOpenings();
    if (!early) {
      expect(receipts).toContainEqual(expect.objectContaining({ clientId: id, fileIds: ["new-file"] }));
      await act(async () => result.resolve({ accepted: true, requestId: "fresh" }));
    }
    expect(box()).toHaveValue(expected);
    expect(screen.queryByText("new.txt")).toBeNull();
    expect(JSON.stringify(savedOpenings())).not.toContain(id);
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

it.each(["Old opening", "Independent saved text"])("keeps files selected before identity when checking a saved opening with %s", async text => {
  const source = { session_id: b.id, revision: "a".repeat(64) };
  useSessionStore.setState({ sessions: [{ ...a, handoff_source: source }, b] });
  sessionStorage.setItem(saved, text);
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "old")]));
  const fetch = vi.fn(async (url: string) => url.endsWith("/attachments")
    ? Response.json({ id: "new-file", name: "new.txt" }) : url.endsWith("/submission?client_id=old")
    ? Response.json({ session_id: a.id, client_request_id: "old", operation: "message",
      accepted: true, request_id: "first", execution: { state: "done", delivery_state: "confirmed" } })
    : Response.json([]));
  vi.stubGlobal("fetch", fetch);
  const view = mount();
  pickFile();
  const send = screen.getByRole("button", { name: "Send message" });
  expect(send).toBeDisabled();
  expect(fetch.mock.calls.some(([url]) => url.endsWith("/attachments"))).toBe(false);
  confirmIdentity();
  await waitFor(() => expect(send).toBeEnabled());
  await act(async () => fireEvent.click(send));
  expect(view.sendMessage).not.toHaveBeenCalled();
  expect(savedOpenings()).toContainEqual({ ...pending(a.id, "old"), originalDraft: false,
    editedHere: text === "Old opening" ? true : undefined });
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  await waitFor(() => expect(savedOpenings()).toEqual([]));
  expect(screen.getByText("new.txt")).toBeVisible();
  expect(box()).toHaveValue(text);
  expect(savedText()).toBe(text);
  expect(snapshot()).toBeNull();
  expect(sessionStorage.getItem(openings)).toBeNull();
  expect(view.sendMessage).not.toHaveBeenCalled();
});

const withdrawnOpening = () => Response.json({ session_id: a.id, client_request_id: "original", operation: "message",
  accepted: true, request_id: "first", execution: { state: "withdrawn", delivery_state: "none", recoverable_input: true } });

it.each(["", "Old opening"])("waits for identity before sending over a legacy receipt (%j)", async text => {
  if (text) sessionStorage.setItem(saved, text);
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original", text)]));
  const lookups: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (!url.includes("/submission?")) return Response.json([]);
    lookups.push(url);
    return withdrawnOpening();
  }));
  const view = mount();
  edit("New version");
  const send = screen.getByRole("button", { name: "Send message" });
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(view.sendMessage).not.toHaveBeenCalled();
  expect(send).toBeDisabled();
  expect(lookups).toEqual([]);
  confirmIdentity();
  fireEvent.click(send);
  expect(view.sendMessage).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  expect(await screen.findByText(/Re-attach 1 file/)).toBeVisible();
  expect(lookups).toEqual([expect.stringMatching(/\/submission\?client_id=original$/)]);
  expect(box()).toHaveValue("New version");
  expect(send).toBeDisabled();
});

it("isolates malformed storage keys without losing later receipts or deleting unknown owners", () => {
  const malformed = ["octopus.text-draft.v1:{", 'octopus.text-draft.v1:[null,"chat","shared"]'];
  for (const key of malformed) sessionStorage.setItem(key, "unattributed");
  const retired = 'octopus.text-draft.v1:["retired","application","other"]';
  sessionStorage.setItem(retired, "old account");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original")]));
  mount();
  expect(screen.getByRole("button", { name: "Retry draft check" })).toBeVisible();
  confirmIdentity();
  expect(screen.getByRole("button", { name: retryOpening })).toBeVisible();
  expect(sessionStorage.getItem(retired)).toBeNull();
  act(() => useSessionStore.getState().setToken(""));
  for (const key of malformed) expect(sessionStorage.getItem(key)).toBe("unattributed");
});

const discardDamage = "Discard damaged data";
it.each(["unparseable primary", "legacy receipts", "both formats"])("shows copyable text without restoring it from %s", mode => {
  if (mode !== "legacy receipts") {
    sessionStorage.setItem(snapshotKey, mode === "unparseable primary" ? "{" : JSON.stringify({
      text: "Snapshot fragment", openings: [null], recovery: null,
    }));
    sessionStorage.setItem(saved, "Plain fragment");
  }
  if (mode !== "unparseable primary") sessionStorage.setItem(openings, JSON.stringify([
    { ...pending(a.id, "lookup"), fileIds: null, text: "Receipt fragment" }, { text: "Unattributed fragment" },
  ]));
  confirmIdentity();
  mount();
  expect(box()).toHaveValue("");
  if (mode !== "legacy receipts") expect(screen.getByText("Plain fragment")).toBeVisible();
  if (mode === "both formats") expect(screen.getByText("Snapshot fragment")).toBeVisible();
  if (mode !== "unparseable primary") {
    expect(screen.getByText("Receipt fragment")).toBeVisible();
    expect(screen.getByText("Unattributed fragment")).toBeVisible();
  }
});

it.each(["legacy", "snapshot"])("keeps recognizable openings when discarding damaged %s data", async format => {
  const fragments = [pending(a.id, "original"), { sessionId: b.id, clientId: "other", fileIds: 3 }, null];
  sessionStorage.setItem(saved, "Stale local text");
  if (format === "legacy") sessionStorage.setItem(openings, JSON.stringify(fragments));
  else sessionStorage.setItem(snapshotKey, JSON.stringify({ text: "Possibly submitted", recovery: null, openings: fragments }));
  const writes: string[] = [];
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method && init.method !== "GET") writes.push(url);
    if (!url.includes("/submission?")) return Response.json([]);
    reads.push(url);
    return withdrawnOpening();
  }));
  const view = mount();
  expect(screen.queryByRole("button", { name: discardDamage })).toBeNull();
  confirmIdentity();
  expect(box()).toHaveValue("");
  expect(screen.getByText(format === "legacy" ? "Stale local text" : "Possibly submitted")).toBeVisible();
  expect(screen.getByText("original")).toBeVisible();
  edit("New local edit");
  pickFile();
  const confirm = vi.spyOn(window, "confirm").mockReturnValueOnce(false).mockReturnValue(true);
  const discard = screen.getByRole("button", { name: discardDamage });
  fireEvent.click(discard);
  expect(confirm).toHaveBeenCalledWith(expect.stringMatching(/permanently/i));
  expect(discard).toBeVisible();
  await act(async () => fireEvent.click(discard));
  expect(writes).toEqual([]);
  expect(screen.getByText("new.txt")).toBeVisible();
  expect(screen.getByRole("button", { name: "Upload new.txt" })).toBeVisible();
  expect(sessionStorage.getItem(saved)).toBeNull();
  expect(sessionStorage.getItem(openings)).toBeNull();
  expect(savedOpenings()).toEqual([]);
  expect(storedLookups().lookups).toContainEqual(expect.objectContaining({ clientId: "original", fileIds: ["original-file"], lookupOnly: true }));
  expect(view.sendMessage).not.toHaveBeenCalled();
  reloadTab();
  confirmIdentity();
  const next = mount();
  expect(box()).toHaveValue("New local edit");
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(next.sendMessage).not.toHaveBeenCalled();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: retryOpening })));
  expect(reads).toEqual([expect.stringContaining(`/${a.id}/submission?client_id=original`)]);
  expect(box()).toHaveValue("New local edit");
  expect(screen.queryByText(/Re-attach/)).toBeNull();
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  expect(screen.getByText("other")).toBeVisible();
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(next.sendMessage).not.toHaveBeenCalled();
  expect(writes).toEqual([]);
});

it.each(["write", "plain", "receipts", "empty"])("survives interrupted discard at %s without exposing stale text", step => {
  sessionStorage.setItem(saved, "Stale local text");
  sessionStorage.setItem(openings, step === "empty" ? "{" : JSON.stringify([pending(a.id, "original")]));
  sessionStorage.setItem(snapshotKey, "{");
  confirmIdentity();
  const view = mount();
  if (step !== "empty") edit("New edit");
  vi.spyOn(window, "confirm").mockReturnValue(true);
  const remove = Storage.prototype.removeItem;
  const failure = step === "write"
    ? vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new DOMException("full"); })
    : vi.spyOn(Storage.prototype, "removeItem").mockImplementation(function (this: Storage, key) {
      if (key === (step === "receipts" ? openings : saved)) throw new DOMException("denied");
      remove.call(this, key);
    });
  fireEvent.click(screen.getByRole("button", { name: discardDamage }));
  expect(view.sendMessage).not.toHaveBeenCalled();
  if (step === "write") {
    expect(screen.getByText(/could not be saved/i)).toBeVisible();
    expect(sessionStorage.getItem(snapshotKey)).toBe("{");
    expect(sessionStorage.getItem(saved)).toBe("Stale local text");
    expect(sessionStorage.getItem(openings)).toContain("original");
    expect(box()).toHaveValue("New edit");
  } else {
    expect(screen.getByText(/older draft data/i)).toBeVisible();
    expect(sessionStorage.getItem(step === "receipts" ? openings : saved)).not.toBeNull();
  }
  failure.mockRestore();
  reloadTab();
  confirmIdentity();
  mount();
  expect(box()).toHaveValue(step === "write" || step === "empty" ? "" : "New edit");
  if (step !== "empty") expect(screen.getByText("original")).toBeVisible();
  if (step !== "write") {
    expect(sessionStorage.getItem(saved)).toBeNull();
    expect(sessionStorage.getItem(openings)).toBeNull();
    expect(screen.queryByRole("button", { name: discardDamage })).toBeNull();
  }
});

it.each(["edit", "send"])("keeps the committed snapshot current after %s while old receipts cannot be removed", async action => {
  sessionStorage.setItem(openings, "{");
  confirmIdentity();
  const sendMessage = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>()
    .mockResolvedValue({ accepted: true });
  const view = mount(sendMessage);
  edit("Before discard");
  const remove = Storage.prototype.removeItem;
  const denied = vi.spyOn(Storage.prototype, "removeItem").mockImplementation(function (this: Storage, key) {
    if (key === openings) throw new DOMException("denied");
    remove.call(this, key);
  });
  vi.spyOn(window, "confirm").mockReturnValue(true);
  fireEvent.click(screen.getByRole("button", { name: discardDamage }));
  expect(screen.getByText(/older draft data/i)).toBeVisible();
  if (action === "edit") edit("Latest edit");
  else {
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Send message" }));
      await Promise.resolve();
    });
  }
  expect(view.sendMessage).toHaveBeenCalledTimes(action === "send" ? 1 : 0);
  expect(sessionStorage.getItem(openings)).toBe("{");
  reloadTab();
  confirmIdentity();
  mount();
  expect(box()).toHaveValue(action === "send" ? "" : "Latest edit");
  expect(screen.getByText(/older draft data/i)).toBeVisible();
  denied.mockRestore();
  edit("Cleanup is available again");
  expect(sessionStorage.getItem(openings)).toBeNull();
  expect(sessionStorage.getItem(snapshotKey)).toBeNull();
  expect(sessionStorage.getItem(saved)).toBe("Cleanup is available again");
});

it.each(["edit ABA", "switch account", "storage", "read failure"])("invalidates discard after %s during confirmation", change => {
  sessionStorage.setItem(snapshotKey, "{");
  confirmIdentity();
  const view = mount();
  edit("Keep me");
  vi.spyOn(window, "confirm").mockImplementation(() => {
    if (change === "edit ABA") { edit("Later"); edit("Keep me"); }
    if (change === "switch account") {
      useSessionStore.getState().setIdentity({ user_id: "other", label: "Other", is_admin: false });
      sessionStorage.setItem(snapshotKey, "replacement");
    }
    if (change === "storage") sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "replacement")]));
    if (change === "read failure") vi.spyOn(Storage.prototype, "getItem").mockImplementationOnce(() => { throw new DOMException(); });
    return true;
  });
  fireEvent.click(screen.getByRole("button", { name: discardDamage }));
  expect(sessionStorage.getItem(snapshotKey)).toBe(change === "switch account" ? "replacement" : "{");
  if (change !== "switch account") expect(box()).toHaveValue("Keep me");
  if (change === "storage" || change === "read failure") {
    expect(screen.queryByRole("button", { name: discardDamage })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry draft check" }));
    if (change === "storage") expect(screen.getByText("replacement")).toBeVisible();
  }
  expect(view.sendMessage).not.toHaveBeenCalled();
});

it.each(["direct", "denied recheck"])("does not revive a resolved retry from a damaged snapshot after discard (%s)", async mode => {
  sessionStorage.setItem(snapshotKey, JSON.stringify({ text: "Old opening",
    recovery: { sessionId: a.id, clientId: "source", opening: true, retryId: "original", requiredFiles: 1 },
    openings: [pending(a.id, "original"), null] }));
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/submission?client_id=original")
    ? Response.json({ session_id: a.id, client_request_id: "original", operation: "message",
      accepted: true, request_id: "first", execution: { state: "done", delivery_state: "confirmed" } })
    : Response.json([])));
  confirmIdentity();
  mount();
  edit("New edit");
  await act(async () => fireEvent.click(screen.getByRole("button", { name: retryOpening })));
  expect(screen.queryByText("original")).toBeNull();
  vi.spyOn(window, "confirm").mockReturnValue(true);
  if (mode === "denied recheck") {
    vi.spyOn(Storage.prototype, "getItem").mockImplementationOnce(() => { throw new DOMException(); });
    fireEvent.click(screen.getByRole("button", { name: discardDamage }));
    fireEvent.click(screen.getByRole("button", { name: "Retry draft check" }));
    expect(screen.queryByText("original")).toBeNull();
  }
  fireEvent.click(screen.getByRole("button", { name: discardDamage }));
  reloadTab();
  confirmIdentity();
  mount();
  expect(screen.queryByRole("button", { name: discardDamage })).toBeNull();
  expect(screen.queryByRole("button", { name: retryOpening })).toBeNull();
  expect(box()).toHaveValue("New edit");
  expect(screen.getByRole("button", { name: "Send message" })).toBeEnabled();
});

it.each([
  { requiredFiles: -1 }, { requiredFiles: 1.5 }, { requiredFiles: 11 }, { opening: "true" }, { sessionId: "" },
])("does not restore text with malformed recovery metadata %j", bad => {
  sessionStorage.setItem(snapshotKey, JSON.stringify({ text: "Uncertain text", openings: [],
    recovery: { sessionId: a.id, requiredFiles: 0, opening: false, ...bad } }));
  confirmIdentity();
  const view = mount();
  expect(box()).toHaveValue("");
  expect(screen.getByText("Uncertain text")).toBeVisible();
  vi.spyOn(window, "confirm").mockReturnValue(true);
  fireEvent.click(screen.getByRole("button", { name: discardDamage }));
  expect(box()).toHaveValue("");
  expect(view.sendMessage).not.toHaveBeenCalled();
});

it("requires a readable legacy key before allowing discard of a broken primary", () => {
  sessionStorage.setItem(snapshotKey, "{");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original")]));
  const read = Storage.prototype.getItem;
  const denied = vi.spyOn(Storage.prototype, "getItem").mockImplementation(function (this: Storage, key) {
    if (key === openings) throw new DOMException("denied");
    return read.call(this, key);
  });
  confirmIdentity();
  mount();
  expect(screen.getByText(/draft could not be read/i)).toBeVisible();
  expect(screen.queryByRole("button", { name: discardDamage })).toBeNull();
  denied.mockRestore();
  fireEvent.click(screen.getByRole("button", { name: "Retry draft check" }));
  expect(screen.getByText("original")).toBeVisible();
  expect(screen.getByRole("button", { name: discardDamage })).toBeVisible();
});

it("keeps an unreadable legacy receipt until the original ID can be checked", async () => {
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original", "")]));
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/submission?client_id=original")
    ? withdrawnOpening() : Response.json([])));
  const view = mount();
  const failure = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new DOMException("denied"); });
  confirmIdentity();
  const retry = screen.getByRole("button", { name: "Retry draft check" });
  edit("Keep this version");
  fireEvent.click(retry);
  expect(screen.getByText(/draft could not be read/i)).toBeVisible();
  expect(screen.queryByRole("button", { name: discardDamage })).toBeNull();
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(view.sendMessage).not.toHaveBeenCalled();
  failure.mockRestore();
  fireEvent.click(retry);
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  expect(await screen.findByText(/Re-attach 1 file/)).toBeVisible();
  expect(box()).toHaveValue("Keep this version");
});

it("keeps retry after consecutive read and write failures on ordinary chat text", () => {
  sessionStorage.setItem(saved, "Old edit");
  confirmIdentity();
  const denied = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new DOMException("denied"); });
  mount();
  const full = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new DOMException("full"); });
  edit("My later edit");
  expect(screen.getByText(/could not be saved/i)).toBeVisible();
  expect(screen.getByText(/draft could not be read/i)).toBeVisible();
  denied.mockRestore();
  full.mockRestore();
  fireEvent.click(screen.getByRole("button", { name: "Retry draft check" }));
  expect(box()).toHaveValue("My later edit");
  expect(savedText()).toBe("My later edit");
  expect(screen.queryByText(/could not be (read|saved)/i)).toBeNull();
});

it("allows an explicit send when reading the saved ordinary draft keeps failing", () => {
  confirmIdentity();
  mount();
  edit("Unsent plain text");
  reloadTab();
  vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new DOMException("denied", "SecurityError"); });
  const view = mount();
  confirmIdentity();
  expect(screen.getByText(/draft could not be read/i)).toBeVisible();
  expect(screen.getByRole("button", { name: "Retry draft check" })).toBeVisible();
  edit("Send from memory");
  const send = screen.getByRole("button", { name: "Send message" });
  expect(send).toBeEnabled();
  fireEvent.click(send);
  expect(view.sendMessage).toHaveBeenCalledExactlyOnceWith(a.id, "Send from memory", undefined,
    undefined, expect.any(String), undefined, a.backend);
});

it.each(["Old opening", ""])("requires the original file after a withdrawn opening reload (%j)", async text => {
  sessionStorage.setItem(saved, text);
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original", text)]));
  const source = { session_id: b.id, revision: "a".repeat(64) };
  useSessionStore.setState({ sessions: [{ ...a, handoff_source: source, fork_prefilled_prompt: "Initial suggestion" }, b] });
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/attachments")
    ? Response.json({ id: "replacement", name: "new.txt" }) : url.endsWith("/submission?client_id=original")
    ? withdrawnOpening() : Response.json([])));
  confirmIdentity();
  const first = mount();
  expect(box()).toHaveValue(text);
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  await waitFor(() => expect(savedOpenings()).toEqual([]));
  expect(screen.getByText(/Re-attach 1 file/)).toBeVisible();
  first.unmount();
  const view = mount();
  expect(box()).toHaveValue(text);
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

it("preserves same-chat editing during confirmation without permitting an incomplete send", async () => {
  sessionStorage.setItem(saved, "Old opening");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original")]));
  const lookup = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/submission?client_id=original")
    ? lookup.promise : Response.json([])));
  confirmIdentity();
  const view = mount();
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  edit("Edited during confirmation");
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(view.sendMessage).not.toHaveBeenCalled();
  edit("Old opening");
  await act(async () => lookup.resolve(withdrawnOpening()));
  expect(screen.getByText(/Re-attach 1 file/)).toBeVisible();
  expect(box()).toHaveValue("Old opening");
  expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
});

it.each(["Old opening", ""])("binds a background withdrawal across navigation, prefill and reload (%j)", async text => {
  sessionStorage.setItem(saved, text);
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original", text)]));
  useSessionStore.setState({ sessions: [a, { ...b, fork_prefilled_prompt: "Suggestion B" }] });
  const lookup = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/submission?client_id=original")
    ? (await lookup.promise).clone() : Response.json([])));
  confirmIdentity();
  mount();
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  await act(async () => lookup.resolve(withdrawnOpening()));
  reloadTab();
  const view = mount();
  confirmIdentity();
  expect(box()).toHaveValue(text);
  expect(await screen.findByText(/Return to the original conversation/)).toBeVisible();
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(view.sendMessage).not.toHaveBeenCalled();
  act(() => useSessionStore.setState({ activeSessionId: a.id }));
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(view.sendMessage).not.toHaveBeenCalled();
  expect(screen.queryByRole("button", { name: retryOpening })).toBeNull();
  expect(await screen.findByText(/Re-attach 1 file/)).toBeVisible();
  expect(box()).toHaveValue(text);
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

it.each(["delete", "discard", "account", "before identity"])("retires the recovery and its files on %s", async end => {
  sessionStorage.setItem(saved, "Old opening");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original")]));
  const uploads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/attachments")) {
      uploads.push(new URL(url).pathname);
      return Response.json({ id: "replacement", name: "new.txt" });
    }
    return url.endsWith("/submission?client_id=original") ? withdrawnOpening() : Response.json([]);
  }));
  confirmIdentity();
  mount();
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  await screen.findByText(/Re-attach 1 file/);
  pickFile();
  await waitFor(() => expect(screen.getByRole("button", { name: "Send message" })).toBeEnabled());
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
  if (end === "before identity") {
    reloadTab();
    act(() => { sessions.remove(a.id); });
    mount();
    confirmIdentity();
  } else if (end === "delete") act(() => { sessions.remove(a.id); });
  else if (end === "account") act(() => {
    useSessionStore.getState().setIdentity({ user_id: "other", label: "Other", is_admin: false });
    useSessionStore.setState({ activeSessionId: b.id, sessions: [b] });
  });
  else fireEvent.click(screen.getByRole("button", { name: "Discard draft" }));
  expect(box()).toHaveValue("");
  expect(screen.queryByText("new.txt")).toBeNull();
  expect(uploads).toEqual([`/api/sessions/${a.id}/attachments`]);
  expect(savedText()).toBeNull();
  expect(screen.queryByRole("button", { name: "Discard draft" })).toBeNull();
});

it.each(["typing", "file", "history"])("does not transfer recovered Files into a new chat draft started by %s", async mode => {
  sessionStorage.setItem(saved, "Old opening");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original")]));
  const uploads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (!url.endsWith("/attachments")) return url.endsWith("/submission?client_id=original") ? withdrawnOpening() : Response.json([]);
    const file = (init?.body as FormData).get("file") as File;
    uploads.push(new URL(url).pathname + "/" + file.name);
    return Response.json({ id: file.name, filename: file.name });
  }));
  confirmIdentity();
  const view = mount();
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  await screen.findByText(/Re-attach 1 file/);
  pickFile();
  const button = () => screen.getByRole("button", { name: "Send message" });
  await waitFor(() => expect(button()).toBeEnabled());
  act(() => {
    useSessionStore.getState().setMessages(b.id, [prompt(1, "Message B")]);
    useSessionStore.setState({ activeSessionId: b.id });
  });
  if (mode === "file") fireEvent.change(screen.getByTestId("attachment-file-input"), {
    target: { files: [new File(["for B"], "b.txt", { type: "text/plain" })] },
  });
  else if (mode === "history") arrow("ArrowUp");
  else edit("Message B");
  await waitFor(() => expect(button()).toBeEnabled());
  expect(uploads).toEqual([`/api/sessions/${a.id}/attachments/new.txt`,
    ...(mode === "file" ? [`/api/sessions/${b.id}/attachments/b.txt`] : [])]);
  expect(screen.queryByRole("button", { name: "Remove new.txt" })).toBeNull();
  fireEvent.click(button());
  expect(view.sendMessage).toHaveBeenCalledExactlyOnceWith(b.id, mode === "file" ? "Old opening" : "Message B",
    mode === "file" ? ["b.txt"] : undefined, undefined, expect.any(String), undefined, b.backend);
});

it("keeps the prior lookup intact when saving the confirmed withdrawal fails", async () => {
  sessionStorage.setItem(saved, "Old opening");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original")]));
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/submission?client_id=original")
    ? withdrawnOpening() : Response.json([])));
  confirmIdentity();
  const view = mount();
  const failure = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new DOMException("full", "QuotaExceededError"); });
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  expect(await screen.findByText(/Text draft could not be saved/)).toBeVisible();
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(view.sendMessage).not.toHaveBeenCalled();
  failure.mockRestore();
  reloadTab();
  confirmIdentity();
  const next = mount();
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(next.sendMessage).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  expect(await screen.findByText(/Re-attach 1 file/)).toBeVisible();
});

it("preserves the original recovery when the visited chat is deleted before identity", async () => {
  sessionStorage.setItem(saved, "Old opening");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original")]));
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/submission?client_id=original")
    ? withdrawnOpening() : Response.json([])));
  confirmIdentity();
  mount();
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  await screen.findByText(/Re-attach 1 file/);
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  reloadTab();
  act(() => { sessions.remove(b.id); });
  act(() => useSessionStore.setState({ activeSessionId: a.id }));
  mount();
  confirmIdentity();
  expect(box()).toHaveValue("Old opening");
  expect(await screen.findByText(/Re-attach 1 file/)).toBeVisible();
});

it.each(["recoverable", "unknown"].flatMap(phase => ["send", "upload"].map(action => ({ phase, action }))))(
  "holds $action until identity resolves a $phase snapshot", async ({ phase, action }) => {
    sessionStorage.setItem(saved, "Old opening");
    sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original")]));
    const uploads: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      if (url.endsWith("/attachments")) {
        uploads.push(new URL(url).pathname);
        return Response.json({ id: "new-file", filename: "new.txt" });
      }
      return url.endsWith("/submission?client_id=original") ? withdrawnOpening() : Response.json([]);
    }));
    confirmIdentity();
    const first = mount(vi.fn().mockResolvedValue({ accepted: false, state: "unknown" }));
    fireEvent.click(screen.getByRole("button", { name: retryOpening }));
    await screen.findByText(/Re-attach 1 file/);
    const button = () => screen.getByRole("button", { name: "Send message" });
    if (phase === "unknown") {
      pickFile();
      await waitFor(() => expect(button()).toBeEnabled());
      await act(async () => fireEvent.click(button()));
      expect(first.sendMessage).toHaveBeenCalledOnce();
    }
    reloadTab();
    uploads.length = 0;
    const view = mount();
    edit("Edited while waiting");
    if (action === "upload") {
      await act(async () => pickFile());
      act(() => useSessionStore.setState({ activeSessionId: b.id }));
      expect(uploads).toEqual([]);
    }
    fireEvent.keyDown(box(), { key: "Enter" });
    expect(view.sendMessage).not.toHaveBeenCalled();
    expect(button()).toBeDisabled();
    confirmIdentity();
    act(() => useSessionStore.setState({ activeSessionId: a.id }));
    expect(box()).toHaveValue("Edited while waiting");
    expect(view.sendMessage).not.toHaveBeenCalled();
    if (action === "send") {
      expect(button()).toBeDisabled();
      pickFile();
    }
    await waitFor(() => expect(uploads).toEqual([`/api/sessions/${a.id}/attachments`]));
    if (phase === "unknown") {
      expect(button()).toBeDisabled();
      expect(screen.getByRole("button", { name: retryOpening })).toBeVisible();
    } else {
      await waitFor(() => expect(button()).toBeEnabled());
      fireEvent.click(button());
      expect(view.sendMessage).toHaveBeenCalledExactlyOnceWith(a.id, "Edited while waiting", ["new-file"],
        undefined, expect.any(String), "original", a.backend);
    }
  });

it("retries identity and a failed snapshot read without overwriting the saved recovery", async () => {
  sessionStorage.setItem(saved, "Old opening");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original")]));
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/auth/identity")) return Response.json({ user_id: "chat-owner", label: "Chat owner", is_admin: false });
    return url.endsWith("/submission?client_id=original") ? withdrawnOpening() : Response.json([]);
  }));
  confirmIdentity();
  mount();
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  await screen.findByText(/Re-attach 1 file/);
  reloadTab();
  const view = mount();
  const failure = vi.spyOn(Storage.prototype, "getItem").mockImplementationOnce(() => { throw new DOMException("denied"); });
  const retry = screen.getByRole("button", { name: "Retry draft check" });
  fireEvent.click(retry);
  expect(await screen.findByText(/draft could not be read/i)).toBeVisible();
  failure.mockRestore();
  edit("Edited during read failure");
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(view.sendMessage).not.toHaveBeenCalled();
  fireEvent.click(retry);
  expect(await screen.findByText(/Re-attach 1 file/)).toBeVisible();
  expect(box()).toHaveValue("Edited during read failure");
  expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
  expect(screen.queryByText(/draft could not be read/i)).toBeNull();
});

it("keeps a deliberate clear while the stored chat snapshot awaits identity and fork prefill", () => {
  confirmIdentity();
  sessionStorage.setItem(openings, JSON.stringify([{ ...pending(b.id, "other"), originalDraft: false }]));
  mount();
  edit("Saved plain text");
  reloadTab();
  useSessionStore.setState({ sessions: [{ ...a, fork_prefilled_prompt: "Suggestion A" }, b] });
  mount();
  edit("Edited while waiting");
  edit("");
  confirmIdentity();
  expect(box()).toHaveValue("");
});

it.each(["recoverable", "unknown", "independent"])("merges edits before identity with a %s draft", async phase => {
  sessionStorage.setItem(saved, "Old opening");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original")]));
  const checks: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/attachments")) return Response.json({ id: "replacement", name: "new.txt" });
    if (!url.includes("/submission?")) return Response.json([]);
    const id = new URL(url).searchParams.get("client_id")!;
    checks.push(id);
    return id === "original" ? withdrawnOpening() : Response.json({ session_id: a.id, client_request_id: id,
      operation: "message", accepted: true, request_id: "retry", execution: { state: "done", delivery_state: "confirmed" } });
  }));
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>().mockResolvedValue({ accepted: false, state: "unknown" });
  confirmIdentity();
  mount(send);
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  await screen.findByText(/Re-attach 1 file/);
  const button = () => screen.getByRole("button", { name: "Send message" });
  if (phase === "unknown") {
    pickFile();
    await waitFor(() => expect(button()).toBeEnabled());
    await act(async () => fireEvent.click(button()));
  }
  reloadTab();
  mount(send);
  if (phase === "independent") act(() => useSessionStore.setState({ activeSessionId: b.id }));
  edit("New before identity");
  act(() => useSessionStore.setState({ activeSessionId: phase === "independent" ? a.id : b.id }));
  confirmIdentity();
  act(() => useSessionStore.setState({ activeSessionId: a.id }));
  expect(box()).toHaveValue("New before identity");
  if (phase === "unknown") {
    await act(async () => pickFile());
    expect(screen.getByText("new.txt")).toBeVisible();
  }
  fireEvent.keyDown(box(), { key: "Enter" });
  if (phase === "independent") {
    expect(send).toHaveBeenCalledExactlyOnceWith(a.id, "New before identity", undefined, undefined, expect.any(String), undefined, a.backend);
    return;
  }
  expect(send).toHaveBeenCalledTimes(phase === "unknown" ? 1 : 0);
  expect(button()).toBeDisabled();
  if (phase === "unknown") {
    fireEvent.click(screen.getByRole("button", { name: retryOpening }));
    await waitFor(() => expect(screen.queryByRole("button", { name: retryOpening })).toBeNull());
    expect(checks).toEqual(["original", send.mock.calls[0][4]]);
    expect(box()).toHaveValue("New before identity");
    expect(screen.getByText("new.txt")).toBeVisible();
  } else {
    expect(await screen.findByText(/Re-attach 1 file/)).toBeVisible();
    pickFile();
    await waitFor(() => expect(button()).toBeEnabled());
    fireEvent.click(button());
    expect(send.mock.calls[0][5]).toBe("original");
  }
});

it("keeps an ordinary recovery on its new message ID after 404 without offering handoff closure", async () => {
  const execution = { state: "withdrawn", state_version: 2, execution_owner_request_id: "ordinary", recoverable_input: true };
  const item = { client_request_id: "saved", request_id: "ordinary", operation: "message", execution };
  const lookups: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/submissions")) return Response.json({ items: [{ ...item, preview: "Saved message", attachment_count: 0 }] });
    if (!url.includes("/submission?")) return Response.json([]);
    const id = new URL(url).searchParams.get("client_id")!;
    if (id === "saved") return Response.json({ session_id: a.id, ...item, accepted: true,
      input: { kind: "message", content: "Saved message", attachment_ids: [], attachments: [] } });
    lookups.push(id);
    return new Response(null, { status: 404 });
  }));
  confirmIdentity();
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>().mockResolvedValue({ accepted: false, state: "unknown" });
  mount(send);
  fireEvent.click(await screen.findByRole("button", { name: "Restore to input" }));
  await waitFor(() => expect(box()).toHaveValue("Saved message"));
  await act(async () => fireEvent.keyDown(box(), { key: "Enter" }));
  const id = send.mock.calls[0][4];
  expect(id).not.toBe("saved");
  expect(send.mock.calls[0][5]).toBe("saved");
  for (let attempt = 0; attempt < 2; attempt++) {
    await act(async () => fireEvent.click(screen.getByRole("button", { name: retryOpening })));
    expect(screen.queryByRole("button", { name: "Close original submission" })).toBeNull();
    expect(screen.getByText(/No receipt found/i)).toBeVisible();
  }
  expect(lookups).toEqual([id, id]);
  expect(send).toHaveBeenCalledOnce();
});

it("checks only the new ID after metadata disappears and preserves edits through refusal and acceptance", async () => {
  sessionStorage.setItem(saved, "Old opening");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original")]));
  const checks: string[] = [];
  const status = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url.endsWith("/attachments")) return Response.json({ id: "replacement", name: "new.txt" });
    if (!url.includes("/submission?")) return Response.json([]);
    checks.push(new URL(url).searchParams.get("client_id")!);
    return checks.length === 1 ? withdrawnOpening() : status.promise;
  }));
  const refusal = deferred<{ accepted: false; message: string }>();
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>()
    .mockReturnValueOnce(refusal.promise).mockResolvedValueOnce({ accepted: false, state: "unknown" });
  useSessionStore.setState({ sessions: [{ ...a, handoff_source: { session_id: b.id, revision: "a".repeat(64) } }, b] });
  confirmIdentity();
  mount(send);
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  expect(await screen.findByText(/Re-attach 1 file/)).toBeVisible();
  const submit = async () => {
    const button = screen.getByRole("button", { name: "Send message" });
    await waitFor(() => expect(button).toBeEnabled());
    await act(async () => fireEvent.click(button));
  };
  pickFile();
  await submit();
  edit("Updated");
  await act(async () => refusal.resolve({ accepted: false, message: "Review this edit" }));
  expect(screen.getByText("Review this edit")).toBeVisible();
  expect(box()).toHaveValue("Updated");
  fireEvent.click(screen.getByRole("button", { name: "Remove new.txt" }));
  expect(screen.getByText(/Re-attach 1 file/)).toBeVisible();
  edit("Old opening");
  act(() => useSessionStore.setState({ sessions: [a, b] }));
  pickFile();
  await submit();
  const id = send.mock.calls[1][4]!;
  expect(id).not.toBe(send.mock.calls[0][4]);
  expect(send.mock.calls.map(call => call[5])).toEqual(["original", "original"]);
  reloadTab();
  mount(send);
  confirmIdentity();
  pickFile();
  await screen.findByRole("button", { name: "Remove new.txt" });
  edit("New text");
  expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
  fireEvent.keyDown(box(), { key: "Enter" });
  edit("Old opening");
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  await act(async () => status.resolve(Response.json({ session_id: a.id, client_request_id: id, operation: "message",
    accepted: true, request_id: "retry", execution: { state: "done", delivery_state: "confirmed" } })));
  expect(checks).toEqual(["original", id]);
  expect(send).toHaveBeenCalledTimes(2);
  expect(box()).toHaveValue("Old opening");
  expect(screen.getByText("new.txt")).toBeVisible();
  await submit();
  expect(send.mock.calls[2][5]).toBeUndefined();
});

it.each(["direct", "GET", "background"])("retires the retry after %s acceptance without consuming the next edit", async via => {
  sessionStorage.setItem(saved, "Old opening");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "original")]));
  const source = { session_id: b.id, revision: "a".repeat(64) };
  useSessionStore.setState({ sessions: [{ ...a, handoff_source: source }, b] });
  const direct = deferred<{ accepted: true; requestId: string }>();
  const status = deferred<Response>();
  const fetch = vi.fn(async (url: string) => url.endsWith("/attachments")
    ? Response.json({ id: "replacement", name: "new.txt" }) : url.endsWith("/submission?client_id=original")
    ? withdrawnOpening() : url.includes("/submission?client_id=") ? status.promise : Response.json([]));
  vi.stubGlobal("fetch", fetch);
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
  if (via === "background") {
    await act(async () => pickFile());
    act(() => useSessionStore.setState({ activeSessionId: b.id }));
  }
  if (via === "GET") await act(async () => status.resolve(Response.json({ session_id: a.id,
    client_request_id: send.mock.calls[0][4], operation: "message", accepted: true, request_id: "next",
    execution: { state: "done", delivery_state: "confirmed" } })));
  else await act(async () => direct.resolve({ accepted: true, requestId: "next" }));
  if (via === "background") {
    expect(screen.getByRole("button", { name: "Send message" })).toBeDisabled();
    expect(fetch.mock.calls.some(([url]) => url.endsWith(`/${b.id}/attachments`))).toBe(false);
    act(() => useSessionStore.setState({ activeSessionId: a.id }));
    fireEvent.click(screen.getByRole("button", { name: "Remove new.txt" }));
  }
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
  expect(savedOpenings()).toEqual([]);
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
  expect(savedText()).toBe("My edits to the handoff");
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
  expect(savedText()).toBe("Latest shared edit");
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
  expect(savedText()).toBeNull();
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

it.each(["both", "legacy only", "unparseable primary", "missing primary"])(
  "keeps a deleted session retired when the legacy receipt write fails (%s)", mode => {
  const preview = mode === "unparseable primary" ? "{Uncertain draft" : "Uncertain draft";
  if (mode === "both") {
    sessionStorage.setItem(snapshotKey, JSON.stringify({ text: preview, openings: [pending(a.id, "retry"), null],
      recovery: { sessionId: a.id, clientId: "source", retryId: "retry", requiredFiles: 1, opening: true } }));
  } else if (mode === "legacy only") {
    sessionStorage.setItem(snapshotKey, JSON.stringify({ text: preview, openings: [null], recovery: null }));
  } else if (mode === "unparseable primary") sessionStorage.setItem(snapshotKey, preview);
  else sessionStorage.setItem(saved, preview);
  const rows = [pending(a.id, "old"), pending(b.id, "old", "Copy this surviving fragment")];
  const legacy = JSON.stringify(mode === "missing primary" ? [...rows, null] : rows);
  sessionStorage.setItem(openings, legacy);
  confirmIdentity();
  mount();
  const write = Storage.prototype.setItem;
  const denied = vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
    if (key === openings) throw new DOMException("denied");
    write.call(this, key, value);
  });
  act(() => { sessions.remove(a.id); useSessionStore.setState({ activeSessionId: b.id }); });
  expect(sessionStorage.getItem(openings)).toBe(legacy);
  expect(screen.getByText(/older draft data/i)).toBeVisible();
  denied.mockRestore();
  vi.spyOn(window, "confirm").mockReturnValue(true);
  // Force a fresh read in the same record before simulating a cold reload.
  vi.spyOn(Storage.prototype, "getItem").mockImplementationOnce(() => { throw new DOMException("denied"); });
  fireEvent.click(screen.getByRole("button", { name: discardDamage }));
  fireEvent.click(screen.getByRole("button", { name: "Retry draft check" }));
  const verify = () => {
    expect(screen.getByText(/older draft data/i)).toBeVisible();
    expect(screen.getByText(preview)).toBeVisible();
    expect(screen.getByText("Copy this surviving fragment")).toBeVisible();
    expect(screen.getByText("old")).toBeVisible();
    expect(box()).toHaveValue("");
    // Revisit the same ID to expose any stale lookup still attached to it.
    act(() => useSessionStore.setState({ activeSessionId: a.id, sessions: [a, b] }));
    expect(screen.queryByRole("button", { name: retryOpening })).toBeNull();
    act(() => useSessionStore.setState({ activeSessionId: b.id }));
  };
  verify();
  reloadTab();
  confirmIdentity();
  mount();
  verify();
  fireEvent.click(screen.getByRole("button", { name: discardDamage }));
  expect(savedOpenings()).toEqual([]);
  expect(storedLookups().lookups).toEqual([expect.objectContaining({ sessionId: b.id, clientId: "old", lookupOnly: true })]);
  expect(snapshot().recovery).toBeNull();
  expect(sessionStorage.getItem(openings)).toBeNull();
  expect(screen.queryByText(/older draft data/i)).toBeNull();
});

it.each(["before identity", "unmounted", "legacy", "legacy at quota"])("retires a deleted session inside damaged storage (%s)", mode => {
  const rows = [pending(a.id, "deleted"), pending(b.id, "survivor", "Keep this fragment"), null];
  if (mode === "legacy" || mode === "legacy at quota") {
    sessionStorage.setItem(saved, "Not safe to restore");
    sessionStorage.setItem(openings, JSON.stringify(rows));
  } else {
    sessionStorage.setItem(snapshotKey, JSON.stringify({ text: "Not safe to restore", openings: rows,
      recovery: { sessionId: a.id, clientId: "source", retryId: "deleted", requiredFiles: 1, opening: true } }));
    sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "old")]));
  }
  if (mode !== "before identity") { confirmIdentity(); mount().unmount(); }
  const write = Storage.prototype.setItem;
  const quota = vi.spyOn(Storage.prototype, "setItem").mockImplementation(function (this: Storage, key, value) {
    if (mode === "legacy at quota" && key === snapshotKey) throw new DOMException("full", "QuotaExceededError");
    write.call(this, key, value);
  });
  act(() => { sessions.remove(a.id); });
  quota.mockRestore();
  if (mode === "before identity") confirmIdentity();
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  mount();
  expect(screen.getByText("survivor")).toBeVisible();
  expect(screen.getByText("Keep this fragment")).toBeVisible();
  expect(box()).toHaveValue("");
  reloadTab();
  confirmIdentity();
  mount();
  expect(screen.getByText("survivor")).toBeVisible();
  expect(screen.getByText("Keep this fragment")).toBeVisible();
  expect(box()).toHaveValue("");
  vi.spyOn(window, "confirm").mockReturnValue(true);
  fireEvent.click(screen.getByRole("button", { name: discardDamage }));
  expect(savedOpenings()).toEqual([]);
  expect(storedLookups().lookups).toEqual([expect.objectContaining({ clientId: "survivor", lookupOnly: true })]);
  expect(snapshot().recovery).toBeNull();
});

it.each([false, true])("forgets every deleted opening without a mounted editor (identity known: %s)", known => {
  const keep = { ...pending(b.id, "same", "Keep B"), originalDraft: false };
  sessionStorage.setItem(saved, "Delete shared");
  sessionStorage.setItem(openings, JSON.stringify([pending(a.id, "same"), pending(a.id, "second"), keep]));
  if (known) { confirmIdentity(); mount().unmount(); }
  act(() => { sessions.remove(a.id); });
  expect(savedText()).toBeNull();
  expect(savedOpenings()).toEqual([keep]);
  if (!known) confirmIdentity();
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  mount();
  expect(box()).toHaveValue("");
  expect(screen.getByRole("button", { name: retryOpening })).toBeVisible();
  expect(savedOpenings()).toEqual([keep]);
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
  expect(savedOpenings()).toHaveLength(2);
  act(() => { sessions.remove(a.id); });
  await act(async () => lookup.resolve(Response.json({ session_id: a.id, client_request_id: "same", operation: "message",
    accepted: true, request_id: "accepted", execution: { state: "done", delivery_state: "confirmed" } }, { status })));
  expect(screen.queryByRole("button", { name: "Close original submission" })).toBeNull();
  expect(screen.getByRole("button", { name: retryOpening })).toBeEnabled();
  expect(savedOpenings()).toEqual([{ ...pending(b.id, "same"), originalDraft: false }]);
  expect(savedText()).toBe("My new shared draft");
});

it.each([false, true])("confirmed current-session deletion clears the shared version even while unmounted=%s", unmounted => {
  confirmIdentity();
  const view = mount();
  edit("Delete with this conversation");
  if (unmounted) view.unmount();
  act(() => { sessions.remove(a.id); });
  expect(savedText()).toBeNull();
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  if (unmounted) mount();
  expect(box()).toHaveValue("");
  edit("Can still edit after deletion");
  expect(box()).toHaveValue("Can still edit after deletion");
  expect(savedText()).toBe("Can still edit after deletion");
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
  expect(savedText()).toBe(expected || null);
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
  expect(savedText()).toBe("Rewound message");
  expect(view.sendMessage).toHaveBeenCalledOnce();
});

it("does not overwrite a deliberate clear while fork metadata is still arriving", () => {
  confirmIdentity(); mount();
  edit("New input while opening"); edit("");
  act(() => useSessionStore.setState({ sessions: [{ ...a, fork_prefilled_prompt: "Late old prompt" }, b] }));
  expect(box()).toHaveValue("");
  expect(savedText()).toBeNull();
});

it.each((["steer", "queued"] as const).flatMap(action =>
  ["accepted", "rejected", "unknown", "edited", "retyped"].map(outcome => ({ action, outcome }))))(
  "keeps an AGY $action draft until its own receipt ($outcome)", async ({ action, outcome }) => {
    confirmIdentity();
    useSessionStore.setState({ sessions: [{ ...a, backend: "antigravity-cli", status: "running" }] });
    useSessionStore.getState().applyDispatchState(a.id, {
      generation: "service", revision: 4, active_request_id: "original", active_operation: "message",
      items: [], paused: false, input_action: action,
    });
    const receipt = deferred<{ accepted: boolean; state?: "unknown"; requestId?: string }>();
    const view = mount(vi.fn(() => receipt.promise));
    const button = screen.getByRole("button", { name: action === "steer" ? "Send to running turn" : "Queue message" });
    edit("My correction");
    fireEvent.click(button);
    expect(view.sendMessage).toHaveBeenCalledOnce();
    expect(box()).toHaveValue("My correction");
    expect(savedText()).toBe("My correction");
    fireEvent.keyDown(box(), { key: "Enter" });
    expect(view.sendMessage).toHaveBeenCalledOnce();
    if (outcome === "edited" || outcome === "retyped") edit("Next edit");
    if (outcome === "retyped") edit("My correction");
    await act(async () => receipt.resolve(outcome === "unknown" ? { accepted: false, state: "unknown" }
      : outcome === "rejected" ? { accepted: false } : { accepted: true, requestId: "saved" }));
    const expected = outcome === "accepted" ? "" : outcome === "edited" ? "Next edit" : "My correction";
    expect(box()).toHaveValue(expected);
    expect(savedText()).toBe(expected || null);
    if (outcome === "unknown") {
      fireEvent.keyDown(box(), { key: "Enter" });
      expect(view.sendMessage).toHaveBeenCalledOnce();
      const id = view.sendMessage.mock.calls[0][4];
      vi.stubGlobal("fetch", vi.fn(async () => Response.json({ session_id: a.id, client_request_id: id,
        operation: "message", request_id: "saved", accepted: true,
        execution: { state: "pending", delivery_state: "none" } })));
      if (action === "queued") edit("Later draft");
      await act(async () => fireEvent.click(screen.getByRole("button", { name: retryOpening })));
      expect(box()).toHaveValue(action === "queued" ? "Later draft" : "");
      expect(view.sendMessage).toHaveBeenCalledOnce();
    }
  });

it.each(["original", "edited", "retyped", "missing"])("reconciles a pending AGY message after reload (%s)", async scenario => {
  confirmIdentity();
  useSessionStore.setState({ sessions: [{ ...a, backend: "antigravity-cli" }] });
  const direct = deferred<{ accepted: true; requestId: string }>();
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>().mockReturnValue(direct.promise);
  mount(send);
  edit("Original correction");
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(send).toHaveBeenCalledOnce();
  const original = send.mock.calls[0][4];
  if (scenario === "retyped") { edit("New draft"); edit("Original correction"); }
  reloadTab();
  const lookup = deferred<Response>();
  const requests: [string, string][] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (!String(url).includes("/submission?")) return Response.json([]);
    requests.push([String(url), init?.method ?? "GET"]);
    return lookup.promise;
  }));
  confirmIdentity();
  mount(send);
  expect(box()).toHaveValue("Original correction");
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(send).toHaveBeenCalledOnce();
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  expect(requests).toEqual([[`${location.origin}/api/sessions/${a.id}/submission?client_id=${original}`, "GET"]]);
  if (scenario === "edited") edit("New draft");
  await act(async () => direct.resolve({ accepted: true, requestId: "saved" }));
  expect(box()).toHaveValue(scenario === "edited" ? "New draft" : "Original correction");
  await act(async () => lookup.resolve(scenario === "missing" ? new Response(null, { status: 404 })
    : Response.json({ session_id: a.id, client_request_id: original, operation: "message", accepted: true,
      request_id: "saved", execution: { state: "done", delivery_state: "confirmed" } })));
  const expected = scenario === "original" ? "" : scenario === "edited" ? "New draft" : "Original correction";
  expect(box()).toHaveValue(expected);
  expect(savedText()).toBe(expected || null);
  if (scenario === "missing") {
    expect(screen.queryByRole("button", { name: "Close original submission" })).toBeNull();
    fireEvent.keyDown(box(), { key: "Enter" });
    expect(screen.getByRole("button", { name: retryOpening })).toBeVisible();
  } else expect(screen.queryByRole("button", { name: retryOpening })).toBeNull();
  expect(send).toHaveBeenCalledOnce();
});

it.each(["plain", "opening", "settled opening", "same text"])("keeps the AGY lookup after an older writer saves %s", async mode => {
  const other = { ...pending(b.id, "real-opening"), originalDraft: false };
  if (mode !== "plain") sessionStorage.setItem(openings, JSON.stringify([other]));
  confirmIdentity();
  useSessionStore.setState({ sessions: [{ ...a, backend: "antigravity-cli" }, b] });
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>().mockResolvedValue({ accepted: false, state: "unknown" });
  mount(send);
  edit("Original text");
  await act(async () => fireEvent.keyDown(box(), { key: "Enter" }));
  const clientId = send.mock.calls[0][4];
  reloadTab();
  const newer = mode === "same text" ? "Original text" : mode === "settled opening" ? "" : "Edit from older client";
  if (mode === "opening") {
    sessionStorage.setItem(snapshotKey, JSON.stringify({ text: newer, recovery: null, openings: [other] }));
  } else {
    if (newer) sessionStorage.setItem(saved, newer);
    sessionStorage.removeItem(snapshotKey);
  }
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/submission?client_id=" + clientId)
    ? Response.json({ session_id: a.id, client_request_id: clientId, operation: "message", accepted: true,
      request_id: "original-request", execution: { state: "pending", delivery_state: "none" } })
    : Response.json([])));
  confirmIdentity();
  mount(send);
  expect(box()).toHaveValue(newer || "Original text");
  expect(screen.getByText(String(clientId))).toBeVisible();
  if (newer) expect(screen.getByText("Original text", { selector: "pre" })).toBeInTheDocument();
  await act(async () => fireEvent.click(screen.getByRole("button", { name: retryOpening })));
  expect(box()).toHaveValue(newer);
  expect(screen.queryByText(String(clientId))).toBeNull();
  expect(sessionStorage.getItem(lookupKey)).toBeNull();
  expect(send).toHaveBeenCalledOnce();
});

it.each(["account", "deletion", "cleanup failure"])("retires an isolated AGY lookup after legacy snapshot removal (%s)", async end => {
  confirmIdentity();
  useSessionStore.setState({ sessions: [{ ...a, backend: "antigravity-cli" }, b] });
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>().mockResolvedValue({ accepted: false, state: "unknown" });
  mount(send);
  edit("Ordinary input");
  await act(async () => fireEvent.keyDown(box(), { key: "Enter" }));
  const clientId = send.mock.calls[0][4];
  reloadTab();
  sessionStorage.removeItem(snapshotKey);
  expect(sessionStorage.getItem(lookupKey)).toContain(clientId);
  if (end === "account") {
    act(() => useSessionStore.getState().setToken("different-account"));
    expect(sessionStorage.getItem(lookupKey)).toBeNull();
    return;
  }
  if (end === "deletion") {
    act(() => { sessions.remove(a.id); });
    expect(sessionStorage.getItem(lookupKey)).toBeNull();
    return;
  }
  mount(send);
  edit("Early edit");
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(send).toHaveBeenCalledOnce();
  confirmIdentity();
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/submission?client_id=" + clientId)
    ? Response.json({ session_id: a.id, client_request_id: clientId, operation: "message", accepted: true,
      request_id: "request", execution: { state: "done", delivery_state: "confirmed" } }) : Response.json([])));
  const remove = Storage.prototype.removeItem;
  const denied = vi.spyOn(Storage.prototype, "removeItem").mockImplementation(function (this: Storage, key) {
    if (key === lookupKey) throw new DOMException("denied");
    remove.call(this, key);
  });
  await act(async () => fireEvent.click(screen.getByRole("button", { name: retryOpening })));
  expect(screen.getByText(/older draft data/i)).toBeVisible();
  expect(sessionStorage.getItem(lookupKey)).not.toContain(clientId);
  denied.mockRestore();
  reloadTab();
  confirmIdentity();
  mount(send);
  expect(box()).toHaveValue("Early edit");
  expect(screen.queryByRole("button", { name: retryOpening })).toBeNull();
});

it("isolates surviving AGY lookup identities while pruning damaged storage before discard", async () => {
  const survivor = { ...pending(a.id, "ordinary-id"), kind: "message" };
  sessionStorage.setItem(snapshotKey, JSON.stringify({ text: "Untrusted", recovery: null,
    openings: [survivor, pending(b.id, "retire-id")] }));
  confirmIdentity();
  mount();
  act(() => { sessions.remove(b.id); });
  expect(savedOpenings()).toEqual([]);
  expect(sessionStorage.getItem(snapshotKey)).not.toContain("ordinary-id");
  expect(sessionStorage.getItem(lookupKey)).not.toContain("retire-id");
  reloadTab();
  confirmIdentity();
  mount();
  expect(screen.getByRole("button", { name: discardDamage })).toBeVisible();
  expect(screen.getByText("Untrusted")).toBeVisible();
  expect(screen.getByText("ordinary-id")).toBeVisible();
  vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 404 })));
  await act(async () => fireEvent.click(screen.getByRole("button", { name: retryOpening })));
  expect(screen.queryByRole("button", { name: "Close original submission" })).toBeNull();
});

it.each([false, true])("keeps pending AGY messages out of legacy openings (existing handoff: %s)", async handoff => {
  const other = { ...pending(b.id, "handoff"), originalDraft: false };
  if (handoff) sessionStorage.setItem(openings, JSON.stringify([other]));
  confirmIdentity();
  useSessionStore.setState({ sessions: [{ ...a, backend: "antigravity-cli" }] });
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>().mockResolvedValue({ accepted: false, state: "unknown" });
  mount(send);
  edit("Ordinary message after the opening");
  await act(async () => fireEvent.keyDown(box(), { key: "Enter" }));
  const clientId = send.mock.calls[0][4];
  const legacy = snapshot();
  expect(legacy.openings).toEqual(handoff ? [other] : []);
  expect(legacy.lookups).toBeUndefined();
  expect(storedLookups().lookups).toMatchObject([{ kind: "message", sessionId: a.id, clientId,
    text: "Ordinary message after the opening", fileIds: [], originalDraft: true }]);
  expect(legacy.text).toBe("");
  expect(sessionStorage.getItem(saved)).toBeNull();
  reloadTab();
  confirmIdentity();
  mount(send);
  expect(box()).toHaveValue("Ordinary message after the opening");
  expect(screen.getByText(String(clientId))).toBeVisible();
  expect(send).toHaveBeenCalledOnce();
});

it("retires the AGY draft owner even if a damaged lookup lost its message kind", () => {
  const receipt = pending(a.id, "damaged-message");
  sessionStorage.setItem(snapshotKey, JSON.stringify({ text: "", recovery: null, lookups: [receipt], openings: [] }));
  confirmIdentity();
  mount();
  expect(box()).toHaveValue("");
  expect(screen.getByText(receipt.clientId)).toBeVisible();
  act(() => { sessions.remove(a.id); });
  expect(sessionStorage.getItem(snapshotKey)).not.toContain(receipt.clientId);
});

it("keeps an AGY retry and its recovery out of the legacy snapshot fields", async () => {
  sessionStorage.setItem(snapshotKey, JSON.stringify({ text: "Saved message", openings: [],
    recovery: { sessionId: a.id, opening: false, requiredFiles: 0 } }));
  confirmIdentity();
  useSessionStore.setState({ sessions: [{ ...a, backend: "antigravity-cli" }] });
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>().mockResolvedValue({ accepted: false, state: "unknown" });
  mount(send);
  await act(async () => fireEvent.keyDown(box(), { key: "Enter" }));
  expect(send).toHaveBeenCalledOnce();
  const id = send.mock.calls[0][4];
  expect(snapshot()).toEqual({ text: "", recovery: null, openings: [] });
  expect(storedLookups().recovery).toMatchObject({ sessionId: a.id, retryId: id });
  reloadTab();
  confirmIdentity();
  mount(send);
  expect(box()).toHaveValue("Saved message");
  expect(screen.getByText(String(id))).toBeVisible();
  expect(chatDraft().store.getState().recovery?.retryId).toBe(id);
});

it.each([false, true])("keeps the original AGY receipt across conversations (reload: %s)", async reload => {
  confirmIdentity();
  useSessionStore.setState({ sessions: [{ ...a, backend: "antigravity-cli" }, b] });
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>().mockResolvedValue({ accepted: false, state: "unknown" });
  mount(send);
  edit("Unconfirmed in A");
  await act(async () => fireEvent.keyDown(box(), { key: "Enter" }));
  const original = send.mock.calls[0][4];
  act(() => useSessionStore.setState({ activeSessionId: b.id }));
  if (reload) { reloadTab(); confirmIdentity(); mount(send); }
  expect(box()).toHaveValue("Unconfirmed in A");
  fireEvent.keyDown(box(), { key: "Enter" });
  expect(send).toHaveBeenCalledOnce();
  const lookup = deferred<Response>();
  const reads: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (!url.includes("/submission?")) return Response.json([]);
    reads.push(url);
    return lookup.promise;
  }));
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  expect(reads).toEqual([`${location.origin}/api/sessions/${a.id}/submission?client_id=${original}`]);
  edit("Independent in B");
  await act(async () => lookup.resolve(Response.json({ session_id: a.id, client_request_id: original,
    operation: "message", accepted: true, request_id: "saved", execution: { state: "done", delivery_state: "confirmed" } })));
  expect(box()).toHaveValue("Independent in B");
  await act(async () => fireEvent.keyDown(box(), { key: "Enter" }));
  expect(send).toHaveBeenCalledTimes(2);
  expect(send.mock.calls[1].slice(0, 2)).toEqual([b.id, "Independent in B"]);
});

it("lets an AGY file-only submission use a new attachment while the first receipt is missing", async () => {
  confirmIdentity();
  useSessionStore.setState({ sessions: [{ ...a, backend: "antigravity-cli" }] });
  let upload = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/attachments")
    ? Response.json({ id: "file-" + ++upload, name: "new.txt" }) : Response.json([])));
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>().mockResolvedValue({ accepted: false, state: "unknown" });
  mount(send);
  const submit = screen.getByRole("button", { name: "Send message" });
  for (const index of [1, 2]) {
    pickFile();
    await waitFor(() => expect(submit).toBeEnabled());
    await act(async () => fireEvent.click(submit));
    await act(async () => fireEvent.keyDown(box(), { key: "Enter" }));
    expect(send).toHaveBeenCalledTimes(index);
    expect(send.mock.calls[index - 1][2]).toEqual(["file-" + index]);
    fireEvent.click(screen.getByRole("button", { name: "Remove new.txt" }));
  }
  expect(send.mock.calls[0][4]).not.toBe(send.mock.calls[1][4]);
});

it.each(["direct", "reload"].flatMap(via => [false, true].map(edited => ({ via, edited }))))(
  "keeps an AGY withdrawal read-only via $via (edited: $edited)", async ({ via, edited }) => {
    confirmIdentity();
    useSessionStore.setState({ sessions: [{ ...a, backend: "antigravity-cli" }] });
    const execution = { state: "withdrawn", recoverable_input: false, delivery_state: "none",
      state_version: 2, execution_owner_request_id: "first" } as const;
    const reply = deferred<{ accepted: true; requestId: string; execution: typeof execution }>();
    const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>().mockReturnValueOnce(reply.promise);
    mount(send);
    edit("Withdrawn elsewhere");
    fireEvent.keyDown(box(), { key: "Enter" });
    const original = send.mock.calls[0][4];
    if (via === "reload") {
      reloadTab();
      confirmIdentity();
      vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith(`/submission?client_id=${original}`)
        ? Response.json({ session_id: a.id, client_request_id: original, operation: "message",
          accepted: true, request_id: "first", execution }) : Response.json([])));
      mount(send);
    }
    if (edited) edit("Independent edit");
    if (via === "reload") await act(async () => fireEvent.click(screen.getByRole("button", { name: retryOpening })));
    else await act(async () => reply.resolve({ accepted: true, requestId: "first", execution }));
    if (!edited) {
      fireEvent.keyDown(box(), { key: "Enter" });
      expect(send).toHaveBeenCalledOnce();
    }
    reloadTab();
    confirmIdentity();
    mount(send);
    expect(screen.getByText(/read-only/i)).toBeVisible();
    expect(document.querySelector("pre")).toHaveTextContent("Withdrawn elsewhere");
    expect(screen.queryByRole("button", { name: retryOpening })).toBeNull();
    expect(box()).toHaveValue(edited ? "Independent edit" : "Withdrawn elsewhere");
    if (!edited) {
      fireEvent.keyDown(box(), { key: "Enter" });
      expect(send).toHaveBeenCalledOnce();
    }
    fireEvent.click(screen.getByRole("button", { name: "Discard saved draft" }));
    expect(box()).toHaveValue(edited ? "Independent edit" : "");
    if (edited) {
      fireEvent.keyDown(box(), { key: "Enter" });
      expect(send).toHaveBeenCalledTimes(2);
      expect(send.mock.calls[1][1]).toBe("Independent edit");
      expect(send.mock.calls[1][5]).toBeUndefined();
    }
  });

it("keeps an AGY draft when a file is added during receipt lookup after reload", async () => {
  confirmIdentity();
  useSessionStore.setState({ sessions: [{ ...a, backend: "antigravity-cli" }] });
  const send = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>().mockResolvedValue({ accepted: false, state: "unknown" });
  mount(send);
  edit("Keep my attachment");
  await act(async () => fireEvent.keyDown(box(), { key: "Enter" }));
  const original = send.mock.calls[0][4];
  reloadTab();
  const lookup = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("/attachments")
    ? Response.json({ id: "upload", name: "new.txt" }) : url.endsWith(`/submission?client_id=${original}`)
    ? lookup.promise : Response.json([])));
  confirmIdentity();
  mount(send);
  fireEvent.click(screen.getByRole("button", { name: retryOpening }));
  pickFile();
  const remove = await screen.findByRole("button", { name: "Remove new.txt" });
  await act(async () => lookup.resolve(Response.json({ session_id: a.id, client_request_id: original,
    operation: "message", accepted: true, request_id: "saved", execution: { state: "done", delivery_state: "confirmed" } })));
  expect(screen.queryByRole("button", { name: retryOpening })).toBeNull();
  expect(box()).toHaveValue("Keep my attachment");
  expect(remove).toBeVisible();
  expect(send).toHaveBeenCalledOnce();
});

it("consumes a message synchronously and never clears a newer draft on its unknown receipt", async () => {
  confirmIdentity();
  const receipt = deferred<{ accepted: false; state: "unknown"; clientRequestId: string }>();
  const view = mount(vi.fn(() => receipt.promise));
  edit("Original message");
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  expect(savedText()).toBeNull();
  edit("New unsent question");
  await act(async () => receipt.resolve({ accepted: false, state: "unknown", clientRequestId: "original-id" }));
  expect(box()).toHaveValue("New unsent question");
  expect(savedText()).toBe("New unsent question");
  expect(screen.getByRole("button", { name: "Retry admission confirmation" })).toBeVisible();
  expect(screen.getByRole("button", { name: "Discard local tracking" })).toBeVisible();
  expect(screen.queryByRole("button", { name: "Restore draft" })).toBeNull();
  expect(view.sendMessage).toHaveBeenCalledOnce();
  edit("");
  expect(savedText()).toBeNull();
  view.unmount(); mount();
  expect(box()).toHaveValue("");
  expect(screen.getByRole("button", { name: "Retry admission confirmation" })).toBeVisible();
});

it("keeps the shared draft on archive and deletion of another session", () => {
  confirmIdentity(); mount(); edit("Keep shared draft");
  act(() => { sessions.archive(a.id); sessions.remove(b.id); });
  expect(savedText()).toBe("Keep shared draft");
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
  expect(savedText()).toBeNull();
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
  if (method === "getItem") expect(screen.getByText(/draft could not be read/i)).toBeVisible();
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
  expect(savedText()).toBeNull();
  expect(box()).toHaveValue("/compact");
  edit("New question"); edit("/compact"); // Even the same characters are a new version.
  accepted = true;
  fireEvent.click(confirm);
  await waitFor(() => expect(screen.queryByRole("button", { name: "Retry admission confirmation" })).toBeNull());
  expect(box()).toHaveValue("/compact");
  expect(savedText()).toBe("/compact");
  expect(requests.map(request => request.method)).toEqual(["POST", "GET", "GET"]);
  expect(requests[2].url).toBe(requests[1].url);
});

it("P2-06: never starts an attachment upload before or during discard of damaged draft storage", async () => {
  const posts: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: unknown, init?: RequestInit) => {
    const path = String(url);
    if (init?.method === "POST" && path.endsWith("/attachments")) {
      posts.push(path);
      return Response.json({ id: "manual-upload", name: "new.txt" });
    }
    return Response.json([]);
  }));
  sessionStorage.setItem(snapshotKey, "{");
  mount();
  // Pre-identity attachment while damaged constrained key exists.
  pickFile();
  expect(posts).toEqual([]);
  confirmIdentity();
  expect(screen.getByRole("button", { name: discardDamage })).toBeVisible();
  // Post-identity attachment while damaged protection is active.
  expect(posts).toEqual([]);
  vi.spyOn(window, "confirm").mockReturnValue(true);
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: discardDamage })); });
  // Discard synchronously pauses pending files before restorePending flips false.
  expect(posts).toEqual([]);
  const upload = screen.getByRole("button", { name: "Upload new.txt" });
  expect(upload).toBeEnabled();
  await act(async () => { fireEvent.click(upload); });
  expect(posts).toHaveLength(1);
});

it("round-trips ordinary marker in isolated lookups and rejects invalid ordinary combinations", () => {
  const ordinaryReceipt = {
    sessionId: a.id, clientId: "ord-roundtrip", text: "Hello", fileIds: ["f1"],
    kind: "message" as const, ordinary: true as const, originalDraft: false,
  };
  const encoded = encodeChat({ text: "New draft", recovery: null, receipts: [ordinaryReceipt] });
  expect(encoded.isolated).not.toBeNull();
  const decoded = decodeChat(encoded.primary, encoded.isolated);
  expect(decoded?.receipts).toEqual([ordinaryReceipt]);
  expect(decoded?.text).toBe("New draft");
  // ordinary cannot combine with originalDraft: true or lookupOnly: true or missing kind
  expect(decodeChat(encoded.primary, JSON.stringify({
    lookups: [{ ...ordinaryReceipt, originalDraft: true }], text: "", recovery: null,
  }))).toBeNull();
  expect(decodeChat(encoded.primary, JSON.stringify({
    lookups: [{ ...ordinaryReceipt, lookupOnly: true }], text: "", recovery: null,
  }))).toBeNull();
  expect(decodeChat(encoded.primary, JSON.stringify({
    lookups: [{ ...ordinaryReceipt, kind: undefined }], text: "", recovery: null,
  }))).toBeNull();
});

it("records ordinary send, hides banner while live WS waits, settles silently, and clears duplicate block on live reject", async () => {
  confirmIdentity();
  const replyA = deferred<import("../lib/submission").SubmissionReply>();
  const replyB = deferred<import("../lib/submission").SubmissionReply>();
  let callIndex = 0;
  const sendMessage = vi.fn<Parameters<typeof ChatView>[0]["sendMessage"]>(() =>
    callIndex++ === 0 ? replyA.promise : replyB.promise);
  mount(sendMessage);

  edit("Ordinary A");
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  expect(sendMessage).toHaveBeenCalledTimes(1);
  const clientA = sendMessage.mock.calls[0][4];
  expect(box()).toHaveValue("");
  // Stored as ordinary in isolated lookups, hidden while live WS is healthy and waiting
  expect(storedLookups()?.lookups?.[0]).toMatchObject({
    sessionId: a.id, clientId: clientA, text: "Ordinary A", kind: "message", ordinary: true, originalDraft: false,
  });
  expect(screen.queryByRole("button", { name: "Discard local tracking" })).toBeNull();

  // Duplicate ordinary message shows explicit error instead of silent return
  edit("Ordinary A");
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  expect(sendMessage).toHaveBeenCalledTimes(1);
  expect(screen.getByText(/awaiting admission check/i)).toBeVisible();

  // Different message B sends freely with independent receipt
  edit("Ordinary B");
  fireEvent.click(screen.getByRole("button", { name: "Send message" }));
  expect(sendMessage).toHaveBeenCalledTimes(2);
  const clientB = sendMessage.mock.calls[1][4];
  expect(clientB).not.toBe(clientA);

  // Composer edit while A & B are in flight survives A's silent settlement
  edit("Fresh composer text");
  await act(async () => {
    replyA.resolve({ accepted: true, requestId: "req-a", clientRequestId: clientA });
  });
  expect(box()).toHaveValue("Fresh composer text");
  expect(storedLookups()?.lookups?.map((r: { clientId: string }) => r.clientId)).toEqual([clientB]);

  // Live reject on B clears duplicate block and shows exactly 1 retrievable card
  await act(async () => {
    replyB.resolve({ accepted: false, message: "Refused by server" });
  });
  expect(storedLookups()).toBeNull();
  expect(screen.getAllByText("Refused by server")).toHaveLength(1);
  expect(screen.getByRole("button", { name: "Restore draft" })).toBeInTheDocument();
});

it("auto-checks ordinary receipt once on reload, shares in-flight GET with manual click, and supports discard with storage warning", async () => {
  const clientId = "ord-reload-1";
  const receipt = {
    sessionId: a.id, clientId, text: "Sent before refresh", fileIds: ["att-1"],
    kind: "message" as const, ordinary: true as const, originalDraft: false,
  };
  const encoded = encodeChat({ text: "Current draft", recovery: null, receipts: [receipt] });
  sessionStorage.setItem(snapshotKey, encoded.primary);
  sessionStorage.setItem(lookupKey, encoded.isolated!);

  const getFlight = deferred<Response>();
  const gets: string[] = [];
  let posts = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: unknown, init?: RequestInit) => {
    const path = String(url);
    if (init?.method === "POST") posts++;
    if (path.includes(`/submission?client_id=${clientId}`)) {
      gets.push(path);
      return (await getFlight.promise).clone();
    }
    return Response.json([]);
  }));

  confirmIdentity();
  const sendMessage = vi.fn();
  mount(sendMessage);

  await waitFor(() => expect(gets).toHaveLength(1));
  expect(posts).toBe(0);
  expect(sendMessage).not.toHaveBeenCalled();
  expect(screen.getByText(/Original attachments: 1 \(local file bytes are not kept after refresh\)/)).toBeVisible();
  expect(screen.getByText(/Removes this tab's local tracking record only/i)).toBeVisible();

  // Overlapping manual check shares the single in-flight GET
  const checkBtn = screen.getByRole("button", { name: /Checking admission/i });
  expect(checkBtn).toBeDisabled();

  // Resolve as 404: stops auto-retry and retains card
  await act(async () => { getFlight.resolve(new Response("Missing", { status: 404 })); });
  await waitFor(() => expect(screen.getByRole("button", { name: "Retry admission confirmation" })).toBeEnabled());
  expect(gets).toHaveLength(1);

  // Storage refusal on discard warns that record may reappear, leaves composer intact
  const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
    throw new DOMException("denied", "SecurityError");
  });
  fireEvent.click(screen.getByRole("button", { name: "Discard local tracking" }));
  expect(screen.getByText(/It may reappear after a refresh/i)).toBeVisible();
  expect(box()).toHaveValue("Current draft");
  setItem.mockRestore();
});

it("never shows Discard local tracking on AGY, handoff, or lookupOnly receipts", async () => {
  const agy = { ...a, id: "agy-session", backend: "antigravity-cli" as const };
  useSessionStore.setState({ activeSessionId: agy.id, sessions: [agy, a] });
  const encoded = encodeChat({
    text: "",
    recovery: null,
    receipts: [
      { sessionId: agy.id, clientId: "agy-1", text: "AGY text", fileIds: [], kind: "message", originalDraft: true },
      { sessionId: agy.id, clientId: "salv-1", text: "Salvaged", fileIds: [], originalDraft: false, lookupOnly: true },
    ],
  });
  sessionStorage.setItem(snapshotKey, encoded.primary);
  sessionStorage.setItem(lookupKey, encoded.isolated!);
  confirmIdentity();
  mount();
  expect(screen.getAllByRole("button", { name: "Retry admission confirmation" }).length).toBeGreaterThanOrEqual(2);
  expect(screen.queryByRole("button", { name: "Discard local tracking" })).toBeNull();
});

it("never resurrects discarded ordinary receipt from late GET response and clears across account switch", async () => {
  const clientId = "ord-late-1";
  const receipt = {
    sessionId: a.id, clientId, text: "Late check", fileIds: [],
    kind: "message" as const, ordinary: true as const, originalDraft: false,
  };
  const encoded = encodeChat({ text: "", recovery: null, receipts: [receipt] });
  sessionStorage.setItem(snapshotKey, encoded.primary);
  sessionStorage.setItem(lookupKey, encoded.isolated!);
  const getFlight = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(async (url: unknown) => {
    if (String(url).includes(`client_id=${clientId}`)) return (await getFlight.promise).clone();
    return Response.json([]);
  }));
  confirmIdentity();
  mount();
  await waitFor(() => expect(screen.getByRole("button", { name: "Discard local tracking" })).toBeVisible());
  fireEvent.click(screen.getByRole("button", { name: "Discard local tracking" }));
  expect(storedLookups()).toBeNull();

  await act(async () => {
    getFlight.resolve(Response.json({
      accepted: true, operation: "message", session_id: a.id, client_request_id: clientId, request_id: "r1",
      execution: { state: "withdrawn", delivery_state: "none", recoverable_input: true },
    }));
  });
  expect(storedLookups()).toBeNull();
  expect(screen.queryByText(/withdrawn before execution/i)).toBeNull();
});

it("shows 1 copyable card for post-reload recoverable ordinary receipt with attachments", async () => {
  const clientId = "ord-rec-att";
  const receipt = {
    sessionId: a.id, clientId, text: "With file", fileIds: ["f1", "f2"],
    kind: "message" as const, ordinary: true as const, originalDraft: false,
  };
  const encoded = encodeChat({ text: "", recovery: null, receipts: [receipt] });
  sessionStorage.setItem(snapshotKey, encoded.primary);
  sessionStorage.setItem(lookupKey, encoded.isolated!);
  vi.stubGlobal("fetch", vi.fn(async (url: unknown) => {
    if (String(url).includes(`client_id=${clientId}`)) {
      return Response.json({
        accepted: true, operation: "message", session_id: a.id, client_request_id: clientId, request_id: "r-att",
        execution: { state: "withdrawn", delivery_state: "none", recoverable_input: true },
      });
    }
    return Response.json([]);
  }));
  confirmIdentity();
  mount();
  await waitFor(() => expect(screen.getByText(/Original attachments: 2/i)).toBeVisible());
  expect(screen.getAllByText(/withdrawn before execution/i)).toHaveLength(1);
});
