import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { handleWsMessage } from "../hooks/useWebSocket";
import { observeAcceptedText, useSessionStore } from "../stores/sessionStore";
import { deferred } from "../test-support/deferred";
import { applySessionSnapshot, loadSessionSnapshot, loadSessionSnapshots, sessionInfoFromDetail } from "./hydrateSession";
import { decodeWsEvent } from "./wsEvents";

const state = useSessionStore.getState;
const attempt = { request_id: "r", attempt_id: "a" };
const metadata = { ...attempt, record: { version: 1, source: {
  kind: "acp", session_id: "root", root_session_id: "root", input_group_id: "1",
} } };
function part(content: string, start = 0, block_seq = 0, omitted = 0) {
  const prefix_bytes = new TextEncoder().encode(content).length;
  return { content: content + (omitted ? "…" : ""), root_text: {
    ...attempt, block_seq, start, end: start + prefix_bytes + omitted, prefix_bytes, truncated: !!omitted,
  } };
}
const delta = (fragment: ReturnType<typeof part>) => ({
  session_id: "s", type: "assistant_delta", ...attempt, ...fragment, runtime_metadata: metadata,
});
const saved = (fragment: ReturnType<typeof part>, seq = 0) => ({
  role: "assistant", type: "text", seq, ...fragment, tool_input: { root_block_seq: fragment.root_text.block_seq },
  runtime_metadata: { ...attempt, record: { ...metadata.record, text_purpose: "progress" } },
  body_state: fragment.root_text.truncated ? "preview" : "inline",
  detail_ref: fragment.root_text.truncated ? `/api/sessions/s/messages/${seq}` : null,
});
const placeholder = (row: ReturnType<typeof saved>) => ({
  role: "assistant", type: "notice", seq: row.seq, body_state: "preview", detail_ref: row.detail_ref,
  identity_unavailable: true, content: "Unavailable", root_text: { ...row.root_text, prefix_bytes: 0, truncated: true },
});
const retry = { ...attempt, attempt_id: "retry" };
function startRetry() {
  handleWsMessage({ type: "attempt_started", session_id: "s", ...retry });
  const text = part("Retry output");
  handleWsMessage({ ...delta(text), ...retry, runtime_metadata: { ...metadata, ...retry }, root_text: { ...text.root_text, ...retry } });
}
const detail = (preview: ReturnType<typeof part> | null, messages: unknown[] = []) => ({
  id: "s", messages, next_message_seq: messages.length, oldest_loaded_seq: messages.length ? 0 : null,
  active_attempt: attempt, root_text_preview: preview,
  dispatch_state: { generation: "service", revision: 1, paused: false, active_request_id: "r", active_operation: "message", items: [] },
});

beforeEach(() => {
  useSessionStore.setState(useSessionStore.getInitialState(), true);
  useSessionStore.setState({ token: "test", activeSessionId: "s", mainView: "chat" });
  applySessionSnapshot("s", detail(null));
});
afterEach(() => vi.unstubAllGlobals());

it("restores without announcing output, deduplicates by bytes and seals by block across late reads", () => {
  const received = vi.fn();
  const release = observeAcceptedText("s", state().accountGeneration, received);
  try {
    const older = detail(part("中…"));
    const start = state();
    applySessionSnapshot("s", older);
    expect(sessionInfoFromDetail(older)).not.toHaveProperty("root_text_preview");
    expect(state().streamingText.s.content).toBe("中…");
    handleWsMessage(delta(part("中…")));
    expect(received).not.toHaveBeenCalled();
    handleWsMessage(delta(part("中…", 6)));
    handleWsMessage(delta(part("…中…🎋", 3)));
    handleWsMessage(delta(part("…中…🎋", 3)));
    applySessionSnapshot("s", older, start);
    expect(received).toHaveBeenCalledTimes(2);
    expect(state().streamingText.s.content).toBe("中…中…🎋");
    const row = saved(part("中", 0, 0, 15));
    handleWsMessage({ ...row, ...attempt, type: "assistant_text", session_id: "s" });
    expect(state().streamingText.s).toBeUndefined();
    applySessionSnapshot("s", detail(null, [row]));
    handleWsMessage(delta(part("中…")));
    expect(state().streamingText.s).toBeUndefined();
    expect(state().messages.s).toMatchObject([{ content: "中…中…🎋…", body_state: "preview", detail_ref: row.detail_ref }]);
    handleWsMessage(delta(part("中…", 0, 1)));
    applySessionSnapshot("s", older, start);
    expect(state().streamingText.s.content).toBe("中…");
    handleWsMessage({ type: "attempt_started", session_id: "s", ...attempt, attempt_id: "next" });
    applySessionSnapshot("s", older, start);
    expect(state().streamingText.s).toBeUndefined();
  } finally { release(); }
});

it.each(["saved", "degraded"])("hands the latest prefix to a %s row as reconnect changes attempts", async kind => {
  handleWsMessage(delta(part("中")));
  const response = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(() => response.promise));
  const read = loadSessionSnapshot("s");
  handleWsMessage(delta(part("🎋", 3)));
  const active = { ...attempt, attempt_id: "retry" };
  const next = part("Retry output");
  const row = saved(part("中", 0, 0, 7));
  const committed = kind === "saved" ? row : placeholder(row);
  const snapshot = detail(null, [committed]);
  const visible: string[][] = [];
  const release = useSessionStore.subscribe(s => {
    const root = s.streamingText.s;
    const previous = (s.messages.s ?? []).map(row => row.content ?? "");
    if (root?.root_text?.attempt_id === attempt.attempt_id) previous.push(root.content);
    visible.push(previous);
  });
  try {
    response.resolve(Response.json({ ...snapshot, active_attempt: active,
      dispatch_state: { ...snapshot.dispatch_state, revision: 2 },
      root_text_commit: { ...attempt, block_seq: 0, committed_seq: 0 },
      root_text_preview: { ...next, root_text: { ...next.root_text, ...active } } }));
    await read;
  } finally { release(); }
  expect(state().messages.s).toMatchObject([{ seq: 0, content: "中🎋…", body_state: "preview", detail_ref: row.detail_ref,
    root_text: { ...row.root_text, prefix_bytes: 7 } }]);
  expect(visible.length).toBeGreaterThan(0);
  for (const shown of visible) expect(shown).toEqual([expect.stringMatching(/^中🎋…?$/)]);
  expect(state().streamingText.s).toMatchObject({ content: next.content, root_text: active });
  handleWsMessage(delta(part("late", 7)));
  expect(state().streamingText.s.content).toBe(next.content);
});

for (const kind of ["saved", "degraded"]) {
  it.each(["attempt", "terminal", "next block"])("keeps the latest " + kind + " prefix when WS %s beats the reconnect GET", async event => {
    handleWsMessage(delta(part("中")));
    const first = deferred<Response>();
    const row = saved(part("中", 0, 0, 7));
    const history = detail(null, [kind === "saved" ? row : placeholder(row)]);
    const confirmed = { ...history, active_attempt: retry, dispatch_state: { ...history.dispatch_state, revision: 2 } };
    const fetch = vi.fn().mockReturnValueOnce(first.promise).mockResolvedValueOnce(Response.json(confirmed));
    vi.stubGlobal("fetch", fetch);
    const reading = loadSessionSnapshot("s");
    handleWsMessage(delta(part("🎋", 3)));
    if (event === "terminal") {
      handleWsMessage({ type: "result", session_id: "s", ...attempt, seq: 1, terminal: true, content: "Done" });
      expect(state().streamingText.s).toBeUndefined();
    }
    if (event === "next block") handleWsMessage(delta(part("Retry output", 0, 1)));
    else startRetry();
    const live = state().streamingText.s;
    expect(live.content).toBe("Retry output");
    const received = vi.fn();
    const release = observeAcceptedText("s", state().accountGeneration, received);
    try {
      first.resolve(Response.json(history));
      await reading;
      await new Promise(resolve => setTimeout(resolve, 0));
      expect(fetch).toHaveBeenCalledTimes(event === "next block" ? 1 : 2);
      expect(state().messages.s.filter(message => message.seq === 0)).toMatchObject([{
        content: "中🎋…", body_state: "preview", detail_ref: row.detail_ref, root_text: { ...row.root_text, prefix_bytes: 7 },
      }]);
      expect(state().streamingText.s).toBe(live);
      expect(state().displacedRoot.s).toBeUndefined();
      expect(received).not.toHaveBeenCalled();
    } finally { release(); }
  });
}

it("transfers only to the matching WS commit even if the first reconnect read failed", async () => {
  handleWsMessage(delta(part("中🎋")));
  const first = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn(() => first.promise));
  const reading = loadSessionSnapshot("s");
  startRetry();
  first.resolve(new Response("", { status: 503 }));
  await expect(reading).rejects.toThrow("HTTP 503");
  const incoming = (block: number, seq: number) => handleWsMessage({ ...saved(part("中", 0, block, 7), seq),
    ...attempt, session_id: "s", type: "assistant_text" });
  incoming(1, 1);
  incoming(0, 0);
  expect(state().messages.s.map(row => row.content)).toEqual(["中🎋…", "中…"]);
  expect(state().streamingText.s.content).toBe("Retry output");
  expect(state().displacedRoot.s).toBeUndefined();
});

it("bounds unmatched prefixes and keeps the latest one through another block's commit", () => {
  for (let block = 0; block < 100; block++) handleWsMessage(delta(part("中🎋", 0, block)));
  const commit = (block: number) => handleWsMessage({ ...saved(part("中", 0, block, 7), block),
    ...attempt, session_id: "s", type: "assistant_text" });
  commit(99);
  expect(state().streamingText.s).toBeUndefined();
  expect(state().displacedRoot.s?.root_text.block_seq).toBe(98);
  commit(97);
  commit(98);
  expect(state().messages.s.map(row => row.content)).toEqual(["中…", "中🎋…", "中🎋…"]);
  expect(state().displacedRoot.s).toBeUndefined();
});

it.each(["service", "account", "forget", "window"])("releases a displaced prefix on %s retirement", retirement => {
  handleWsMessage(delta(part("中🎋")));
  startRetry();
  const snapshot = detail(null, [saved(part("中", 0, 0, 7))]);
  if (retirement === "service") snapshot.dispatch_state.generation = "next";
  if (retirement === "account") state().setToken("other");
  if (retirement === "forget") state().forgetSession("s");
  if (retirement === "window") state().setMessages("s", []);
  applySessionSnapshot("s", snapshot);
  expect(state().messages.s).toMatchObject([{ content: "中…", root_text: { prefix_bytes: 3 } }]);
});

it.each(["detail", "ws"])("seals rows visible before the next attempt is confirmed by %s", via => {
  handleWsMessage(delta(part("中🎋")));
  const active = { ...attempt, attempt_id: "retry" };
  const old = saved(part("中", 0, 0, 7));
  const next = saved(part("Already saved"), 1);
  const both = detail(null, [old, { ...next, root_text: { ...next.root_text, ...active },
    runtime_metadata: { ...next.runtime_metadata, ...active } }]);
  applySessionSnapshot("s", { ...both, active_attempt: active, dispatch_state: { ...both.dispatch_state, revision: 2 },
    root_text_commit: { ...attempt, block_seq: 0, committed_seq: 0 } }, state(), via === "ws");
  if (via === "ws") handleWsMessage({ type: "attempt_started", session_id: "s", ...active });
  const replay = delta(part("Already saved"));
  handleWsMessage({ ...replay, ...active, runtime_metadata: { ...metadata, ...active }, root_text: { ...replay.root_text, ...active } });
  expect(state().messages.s.map(row => row.content)).toEqual(["中🎋…", "Already saved"]);
  expect(state().streamingText.s).toBeUndefined();
});

it("uses only the persisted prefix after a service change, even for a matching block", () => {
  handleWsMessage(delta(part("中🎋")));
  const snapshot = detail(null, [saved(part("中", 0, 0, 7))]);
  applySessionSnapshot("s", { ...snapshot, active_attempt: null,
    dispatch_state: { ...snapshot.dispatch_state, generation: "restarted", active_request_id: null, active_operation: null } });
  expect(state().messages.s).toMatchObject([{ seq: 0, content: "中…", root_text: { prefix_bytes: 3 } }]);
  expect(state().streamingText.s).toBeUndefined();
});

it("recovers a missing interval once and never appends over a persistent gap", async () => {
  const response = deferred<Response>();
  const fetch = vi.fn(() => response.promise);
  vi.stubGlobal("fetch", fetch);
  handleWsMessage(delta(part("中", 0, 0, 5)));
  handleWsMessage(delta(part("tail", 8)));
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(state().streamingText.s.content).toBe("中…");
  response.resolve(Response.json(detail(part("中🎋", 0, 0, 5))));
  await vi.waitFor(() => expect(state().streamingText.s.content).toBe("中🎋…"));
  handleWsMessage(delta(part("tail", 8)));
  expect(fetch).toHaveBeenCalledTimes(1);
  handleWsMessage(delta(part("!tail", 7)));
  expect(state().streamingText.s.content).toBe("中🎋!tail");
});

it("rejects invented coverage and cross-attempt ranges", () => {
  const frame = delta(part("🎋…"));
  for (const patch of [{ prefix_bytes: 5 }, { end: 8 }, { start: -1 }, { attempt_id: "other" }, { truncated: true }]) {
    expect(decodeWsEvent({ ...frame, root_text: { ...frame.root_text, ...patch } }).kind).toBe("invalid");
  }
  applySessionSnapshot("s", detail(part("no start", 3)));
  expect(state().streamingText.s).toBeUndefined();
});

it("shares a reconnect read and keeps a later block through old previews, commits and attempts", async () => {
  const response = deferred<Response>();
  const fetch = vi.fn((url: string) => url.endsWith("?view=browser") ? response.promise : Promise.resolve(Response.json([])));
  vi.stubGlobal("fetch", fetch);
  const pending = loadSessionSnapshots("s");
  handleWsMessage(delta(part("🎋", 3, 1)));
  expect(state().streamingText.s.content).toBe("…");
  response.resolve(Response.json(detail(part("中🎋", 0, 1))));
  await pending;
  expect(fetch.mock.calls.filter(([url]) => url.endsWith("?view=browser"))).toHaveLength(1);
  expect(state().streamingText.s.content).toBe("中🎋");
  const row = saved(part("中🎋"));
  handleWsMessage({ ...row, ...attempt, type: "assistant_text", session_id: "s" });
  const start = state();
  applySessionSnapshot("s", detail(part("中🎋"), [row]));
  expect(state().streamingText.s.root_text?.block_seq).toBe(1);
  const next = { ...attempt, attempt_id: "retry" };
  handleWsMessage({ type: "attempt_started", session_id: "s", ...next });
  const newer = part("new");
  handleWsMessage({ ...delta(newer), ...next, runtime_metadata: { ...metadata, ...next }, root_text: { ...newer.root_text, ...next } });
  applySessionSnapshot("s", detail(part("old", 0, 1), [row]), start);
  handleWsMessage(delta(part("old", 0, 2)));
  expect(state().streamingText.s.content).toBe("new");
  expect(state().messages.s).toHaveLength(1);
});

it("keeps the omission after a failed read without requesting a duplicate or losing the real commit", async () => {
  const fetch = vi.fn(async () => new Response("", { status: 503 }));
  vi.stubGlobal("fetch", fetch);
  handleWsMessage(delta(part("First")));
  const gap = delta(part("tail", 6));
  handleWsMessage(gap);
  await vi.waitFor(() => expect(fetch).toHaveBeenCalledOnce());
  handleWsMessage(gap);
  expect(state().streamingText.s.content).toBe("First…");
  handleWsMessage({ ...saved(part("First tail")), ...attempt, type: "assistant_text", session_id: "s" });
  expect(state().messages.s).toMatchObject([{ content: "First tail" }]);
  expect(state().streamingText.s).toBeUndefined();
  expect(fetch).toHaveBeenCalledOnce();
});

it("keeps a newer prefix through a competing history read and replaces the unavailable row at the same seq", () => {
  const commit = { ...attempt, block_seq: 0, committed_seq: 0 };
  handleWsMessage(delta(part("中🎋")));
  applySessionSnapshot("s", { ...detail(null), root_text_commit: commit, root_text_recheck: true });
  expect(state().streamingText.s.content).toBe("中🎋");
  expect(state().rootTextPending.s).toEqual(commit);
  handleWsMessage({ type: "browser_unavailable", session_id: "s", seq: 0, message: "Unavailable",
    identity_unavailable: true, detail_ref: "/api/sessions/s/messages/0" });
  const row = saved(part("中", 0, 0, 5));
  handleWsMessage({ ...row, ...attempt, type: "assistant_text", session_id: "s" });
  expect(state().rootTextPending.s).toBeUndefined();
  expect(state().messages.s).toMatchObject([{ seq: 0, content: "中🎋…" }]);
  expect(state().streamingText.s).toBeUndefined();
});

it("keeps a failed history read visible when automatic gap recovery also fails", async () => {
  const fetch = vi.fn(async () => new Response("", { status: 503 }));
  vi.stubGlobal("fetch", fetch);
  await expect(loadSessionSnapshot("s")).rejects.toThrow("HTTP 503");
  const error = state().transcriptReadErrors.s;
  expect(error).toContain("503");
  handleWsMessage({ type: "attempt_started", session_id: "s", ...attempt });
  handleWsMessage(delta(part("tail", 8)));
  await new Promise(resolve => setTimeout(resolve, 0));
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(state().transcriptReadErrors.s).toBe(error);
  applySessionSnapshot("s", detail(part("content tail")));
  expect(state().transcriptReadErrors.s).toBeUndefined();
});

it("keeps the missing commit across out-of-order GETs with equal highs until its block arrives", async () => {
  const late = deferred<Response>(), earlier = deferred<Response>();
  vi.stubGlobal("fetch", vi.fn().mockReturnValueOnce(late.promise).mockReturnValueOnce(earlier.promise));
  const first = saved(part("First"));
  const snapshot = detail(null, [first]);
  const pending = { ...attempt, block_seq: 1, committed_seq: 1 };
  const oldRead = loadSessionSnapshot("s");
  const newRead = loadSessionSnapshot("s");
  earlier.resolve(Response.json({ ...snapshot, root_text_commit: pending, root_text_recheck: true }));
  await newRead;
  expect(state().rootTextPending.s).toBeDefined();
  late.resolve(Response.json(snapshot));
  await oldRead;
  expect(state().rootTextPending.s).toEqual(pending);
  const other = saved(part("Other", 0, 2), 1);
  applySessionSnapshot("s", detail(null, [first, other]));
  expect(state().rootTextPending.s).toEqual(pending);
  applySessionSnapshot("s", detail(null, [first, saved(part("Second", 0, 1), 1)]));
  expect(state().rootTextPending.s).toBeUndefined();
});

it.each(["ws", "get"])("moves a live prefix to one saved placeholder on degraded %s delivery", channel => {
  const root_text = part("", 0, 0, 10).root_text;
  const props = { seq: 0, root_text, identity_unavailable: true, detail_ref: "/api/sessions/s/messages/0" };
  const frame = { ...props, type: "browser_unavailable", session_id: "s", message: "Unavailable" };
  const row = { ...props, role: "assistant", type: "notice", body_state: "preview", content: "Unavailable" };
  handleWsMessage(delta(part("中🎋")));
  if (channel === "ws") handleWsMessage(frame);
  else applySessionSnapshot("s", detail(null, [row]));
  expect(state().streamingText.s).toBeUndefined();
  expect(state().messages.s).toMatchObject([{ content: "中🎋…", seq: 0, body_state: "preview",
    detail_ref: props.detail_ref, root_text: { ...root_text, prefix_bytes: 7 } }]);
  applySessionSnapshot("s", detail(null, [row]));
  handleWsMessage(frame);
  expect(state().messages.s).toMatchObject([{ content: "中🎋…" }]);
  handleWsMessage({ ...saved(part("中🎋尾")), ...attempt, type: "assistant_text", session_id: "s" });
  expect(state().messages.s).toMatchObject([{ content: "中🎋尾", body_state: "inline" }]);
  applySessionSnapshot("s", detail(null, [row]));
  expect(state().messages.s).toMatchObject([{ content: "中🎋尾" }]);
  for (const patch of [{ seq: undefined }, { detail_ref: null }, { identity_unavailable: false },
    { root_text: part("fake").root_text }]) {
    expect(decodeWsEvent({ ...frame, ...patch }).kind).toBe("invalid");
  }
});

it.each([["中", 21843], ["🎋", 16382], ['"', 32765]] as const)("caps local %s at 64 KiB of JSON", (scalar, count) => {
  const chunk = scalar.repeat(8192);
  const bytes = new TextEncoder().encode(chunk).length;
  for (let index = 0; index < 5; index++) handleWsMessage(delta(part(chunk, index * bytes)));
  const shown = state().streamingText.s;
  expect(shown.content).toBe(scalar.repeat(count) + "…");
  expect(new TextEncoder().encode(JSON.stringify(shown.content)).length).toBeLessThanOrEqual(65536);
  expect(shown.root_text).toMatchObject({ prefix_bytes: new TextEncoder().encode(scalar.repeat(count)).length,
    end: 5 * bytes, truncated: true });
});
