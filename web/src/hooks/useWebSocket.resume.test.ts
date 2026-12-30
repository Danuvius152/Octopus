import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useSessionStore } from "../stores/sessionStore";
import { Socket } from "../test-support/socket";
import { handleWsMessage, useWebSocket } from "./useWebSocket";

beforeEach(() => {
  vi.useFakeTimers();
  Socket.reset();
  vi.stubGlobal("WebSocket", Socket);
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([])));
  useSessionStore.setState({ ...useSessionStore.getInitialState(), token: "first" }, true);
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  localStorage.removeItem("octopus_token");
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

function open(socket: Socket) {
  act(() => {
    socket.readyState = Socket.OPEN;
    socket.onopen?.();
  });
}

function visibility(state: DocumentVisibilityState) {
  vi.spyOn(document, "visibilityState", "get").mockReturnValue(state);
  act(() => { document.dispatchEvent(new Event("visibilitychange")); });
}

const advance = (ms: number) => act(() => { vi.advanceTimersByTime(ms); });
const frames = (socket: Socket) => socket.send.mock.calls.map(([data]) => JSON.parse(data));
const pong = (socket: Socket, id: number) => act(() => {
  socket.onmessage?.({ data: JSON.stringify({ type: "pong", probe_id: id }) });
});

it("keeps healthy subscriptions and the original receipt through repeated foreground events", async () => {
  const { result } = renderHook(useWebSocket);
  const socket = Socket.instances[0];
  open(socket);
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  const input = result.current.sendMessage("s", "once");
  const reads = vi.mocked(fetch).mock.calls.length;
  visibility("visible");
  const [, probe] = frames(socket);
  expect(probe).toMatchObject({ type: "ping", probe_id: expect.any(Number) });
  pong(socket, probe.probe_id);
  act(() => socket.onmessage?.({ data: JSON.stringify({ type: "submission", session_id: "s",
    client_request_id: frames(socket)[0].client_request_id, request_id: "r", accepted: true }) }));
  await expect(input).resolves.toMatchObject({ accepted: true, requestId: "r" });
  advance(31_000);
  expect(Socket.instances).toHaveLength(1);
  expect(fetch).toHaveBeenCalledTimes(reads);
  expect(useSessionStore.getState().messages).toEqual({});
});

it("allows a slow write and its queued probe reply to finish without dropping a submission", async () => {
  const { result } = renderHook(useWebSocket);
  const socket = Socket.instances[0];
  open(socket);
  const input = result.current.sendMessage("s", "one submission");
  visibility("visible");
  const [sent, probe] = frames(socket);
  advance(8_000);
  act(() => socket.onmessage?.({ data: JSON.stringify({ type: "assistant_text", session_id: "s", content: "busy" }) }));
  advance(8_000);
  expect(Socket.instances).toHaveLength(1);
  pong(socket, probe.probe_id);
  act(() => socket.onmessage?.({ data: JSON.stringify({ type: "submission", session_id: "s",
    client_request_id: sent.client_request_id, request_id: "r", accepted: true }) }));
  await expect(input).resolves.toMatchObject({ accepted: true });
  advance(30_000);
  expect(Socket.instances).toHaveLength(1);
});

it("settles a queued control before a slow probe reply crosses the control deadline", async () => {
  const { result } = renderHook(useWebSocket);
  const socket = Socket.instances[0];
  open(socket);
  const control = result.current.cancelCompact("s", "old", "retired");
  visibility("visible");
  const [sent, probe] = frames(socket);
  advance(8_000);
  act(() => socket.onmessage?.({ data: JSON.stringify({ type: "command_receipt", operation: "cancel_compact",
    session_id: "s", client_command_id: sent.client_command_id, accepted: false, code: "stale_command" }) }));
  advance(8_000);
  pong(socket, probe.probe_id);
  await expect(control).resolves.toMatchObject({ accepted: false, code: "stale_command" });
  expect(useSessionStore.getState().controlCommands[sent.client_command_id].state).toBe("failed");
});

it.each(["reply", "silence"])("keeps a busy socket while ping waits behind a command, then observes %s", end => {
  renderHook(useWebSocket);
  const socket = Socket.instances[0];
  open(socket);
  visibility("visible");
  for (let seq = 0; seq < 4; seq++) {
    advance(20_000);
    act(() => socket.onmessage?.({ data: JSON.stringify({ type: "assistant_text", session_id: "s", seq, content: "progress" }) }));
    expect(Socket.instances).toHaveLength(1);
    expect(useSessionStore.getState().messages.s).toHaveLength(seq + 1);
  }
  advance(29_999);
  expect(Socket.instances).toHaveLength(1);
  const [probe] = frames(socket);
  if (end === "reply") pong(socket, probe.probe_id);
  else {
    pong(socket, probe.probe_id + 1);
    act(() => socket.onmessage?.({ data: JSON.stringify({ type: "unknown" }) }));
    window.dispatchEvent(new Event("online"));
  }
  advance(1);
  advance(30_000);
  expect(frames(socket)).toHaveLength(1);
  expect(Socket.instances).toHaveLength(end === "reply" ? 1 : 2);
});

it.each(["reply", "silence"])("keeps a quiet command alive for 31s, then observes %s", end => {
  renderHook(useWebSocket);
  const socket = Socket.instances[0];
  open(socket);
  visibility("visible");
  const [probe] = frames(socket);
  for (let i = 0; i < 3; i++) {
    advance(10_000);
    act(() => socket.onmessage?.({ data: JSON.stringify({ type: "reader_busy" }) }));
  }
  advance(1000);
  expect(Socket.instances).toHaveLength(1);
  expect(frames(socket)).toEqual([probe]);
  expect(useSessionStore.getState().messages).toEqual({});
  if (end === "reply") pong(socket, probe.probe_id);
  advance(28_999);
  expect(Socket.instances).toHaveLength(1);
  advance(1);
  expect(Socket.instances).toHaveLength(end === "reply" ? 1 : 2);
});

it.each(["reply", "silence"])("ends a continuously busy probe unconfirmed and permits a new probe with %s", async end => {
  const report = vi.spyOn(console, "info").mockImplementation(() => {});
  const { result } = renderHook(useWebSocket);
  const socket = Socket.instances[0];
  open(socket);
  visibility("visible");
  const [probe] = frames(socket);
  const input = result.current.sendMessage("s", "once");
  const control = result.current.cancelCompact("s", "r", "g");
  const [, sent, command] = frames(socket);
  for (let i = 1; i <= 11; i++) {
    advance(10_000);
    act(() => socket.onmessage?.({ data: JSON.stringify({ type: "reader_busy" }) }));
    if (i === 2) await expect(control).resolves.toMatchObject({ state: "unknown" });
    if (i === 3) await expect(input).resolves.toMatchObject({ state: "unknown", clientRequestId: sent.client_request_id });
  }
  advance(9_999);
  act(() => { window.dispatchEvent(new Event("online")); });
  expect(frames(socket)).toEqual([probe, sent, command]);
  expect(report).not.toHaveBeenCalled();
  advance(1);
  expect(report).toHaveBeenCalledWith(expect.stringContaining("round trip unconfirmed"));
  expect(useSessionStore.getState().connected).toBe(true);
  expect(useSessionStore.getState().controlCommands[command.client_command_id].state).toBe("unknown");
  act(() => socket.onmessage?.({ data: JSON.stringify({ type: "reader_busy" }) }));
  expect(Socket.instances).toHaveLength(1);
  act(() => { window.dispatchEvent(new Event("online")); });
  const next = frames(socket)[3];
  expect(next.type).toBe("ping");
  expect(next.probe_id).not.toBe(probe.probe_id);
  pong(socket, probe.probe_id);
  if (end === "reply") pong(socket, next.probe_id);
  advance(30_000);
  expect(Socket.instances).toHaveLength(end === "reply" ? 1 : 2);
  expect(frames(socket)).toEqual([probe, sent, command, next]);
  expect(report).toHaveBeenCalledTimes(1);
});

it.each([9, 11])("prioritizes 30s of silence at the probe limit after %i business events", count => {
  const report = vi.spyOn(console, "info").mockImplementation(() => {});
  renderHook(useWebSocket);
  const socket = Socket.instances[0];
  open(socket);
  visibility("visible");
  for (let i = 0; i < count; i++) {
    advance(10_000);
    act(() => socket.onmessage?.({ data: JSON.stringify({ type: "assistant_text", session_id: "s", seq: i, content: "work" }) }));
  }
  advance(120_000 - count * 10_000);
  expect(report).toHaveBeenCalledTimes(count === 9 ? 0 : 1);
  if (count === 11) advance(40_000);
  expect(Socket.instances).toHaveLength(count === 9 ? 2 : 1);
});

it("ignores internal frames outside the captured socket", () => {
  renderHook(useWebSocket);
  const socket = Socket.instances[0];
  open(socket);
  visibility("visible");
  advance(20_000);
  const before = useSessionStore.getState();
  handleWsMessage({ type: "reader_busy" });
  handleWsMessage({ type: "pong", probe_id: frames(socket)[0].probe_id });
  expect(useSessionStore.getState()).toBe(before);
  advance(10_000);
  expect(Socket.instances).toHaveLength(2);
});

it("cancels a hidden deadline and rejects a previous probe's reply on the same socket", () => {
  renderHook(useWebSocket);
  const socket = Socket.instances[0];
  open(socket);
  visibility("visible");
  visibility("hidden");
  window.dispatchEvent(new Event("online"));
  advance(30_000);
  expect(Socket.instances).toHaveLength(1);
  expect(frames(socket)).toHaveLength(1);
  visibility("visible");
  expect(frames(socket)).toHaveLength(2);
  pong(socket, frames(socket)[0].probe_id);
  advance(30_000);
  expect(Socket.instances).toHaveLength(2);
});

it("cannot confirm a new socket with a queued pong from a retired socket", () => {
  renderHook(useWebSocket);
  const first = Socket.instances[0];
  open(first);
  visibility("visible");
  advance(30_000);
  const second = Socket.instances[1];
  open(second);
  visibility("visible");
  pong(first, frames(second)[0].probe_id);
  advance(30_000);
  expect(Socket.instances).toHaveLength(3);
});

it("retires deadlines across accounts and unmount, even with queued old callbacks", () => {
  const hook = renderHook(useWebSocket);
  const old = Socket.instances[0];
  open(old);
  visibility("visible");
  act(() => useSessionStore.setState({ token: "second", accountGeneration: 1 }));
  const current = Socket.instances[1];
  open(current);
  pong(old, frames(old)[0].probe_id);
  act(() => old.onclose?.({ code: 4001 }));
  advance(31_000);
  expect(useSessionStore.getState()).toMatchObject({ connected: true, token: "second" });
  expect(Socket.instances).toHaveLength(2);
  visibility("visible");
  hook.unmount();
  advance(31_000);
  expect(Socket.instances).toHaveLength(2);
});

it.each([true, false])("bounds an existing handshake on resume (opens: %s)", (opens) => {
  renderHook(useWebSocket);
  const socket = Socket.instances[0];
  visibility("visible");
  expect(frames(socket)).toEqual([]);
  if (opens) open(socket);
  advance(30_000);
  expect(Socket.instances).toHaveLength(opens ? 1 : 2);
});

it("replaces a connection that cannot send the probe", () => {
  renderHook(useWebSocket);
  const first = Socket.instances[0];
  open(first);
  first.send.mockImplementationOnce(() => { throw new Error("disconnected"); });
  visibility("visible");
  expect(first.readyState).toBe(Socket.CLOSED);
  expect(Socket.instances).toHaveLength(2);
});

it("retires a rejected login even without storage notifications and recovers only a new login", async () => {
  localStorage.setItem("octopus_token", "first");
  renderHook(useWebSocket);
  const socket = Socket.instances[0];
  open(socket);
  visibility("visible");
  const cookie = vi.spyOn(document, "cookie", "set");
  const read = vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => { throw new Error("denied"); });
  socket.close();
  await act(async () => socket.onclose?.({ code: 4001 }));
  expect(useSessionStore.getState()).toMatchObject({ token: "", connected: false });
  advance(60_000);
  expect(Socket.instances).toHaveLength(1);
  read.mockRestore();
  expect(localStorage.getItem("octopus_token")).toBe("first");
  act(() => { window.dispatchEvent(new Event("focus")); });
  expect(useSessionStore.getState().token).toBe("");
  expect(Socket.instances).toHaveLength(1);
  localStorage.setItem("octopus_token", "second");
  act(() => { window.dispatchEvent(new Event("focus")); });
  expect(useSessionStore.getState().token).toBe("second");
  expect(Socket.instances).toHaveLength(2);
  expect(cookie).not.toHaveBeenCalled();
});

it("honors revocation during a probe and never retries the rejected login", () => {
  renderHook(useWebSocket);
  const socket = Socket.instances[0];
  open(socket);
  visibility("visible");
  socket.close();
  act(() => socket.onclose?.({ code: 4001 }));
  advance(31_000);
  expect(useSessionStore.getState().token).toBe("");
  expect(Socket.instances).toHaveLength(1);
});

it("retires a half-open socket without waiting for close or resending unconfirmed operations", async () => {
  const { result } = renderHook(useWebSocket);
  const first = Socket.instances[0];
  open(first);
  visibility("visible");
  advance(25_000);
  const input = result.current.sendMessage("s", "once");
  const control = result.current.cancelCompact("s", "r", "g");
  act(() => { window.dispatchEvent(new Event("online")); });
  expect(frames(first).map(f => f.type)).toEqual(["ping", "send_message", "cancel_compact"]);
  expect(Socket.instances).toHaveLength(1);
  advance(5_000);
  expect(first.readyState).toBe(Socket.CLOSED);
  expect(Socket.instances).toHaveLength(2);
  expect(useSessionStore.getState().connected).toBe(false);
  const id = frames(first)[1].client_request_id;
  await expect(input).resolves.toMatchObject({ state: "unknown", clientRequestId: id });
  await expect(control).resolves.toMatchObject({ state: "unknown" });
  const replacement = Socket.instances[1];
  open(replacement);
  expect(frames(replacement)).toEqual([]);
  const next = result.current.sendMessage("s", "once", undefined, undefined, id);
  visibility("visible");
  pong(first, frames(replacement)[1].probe_id);
  const reply = (request_id: string) => ({ data: JSON.stringify({ type: "submission", session_id: "s",
    client_request_id: id, accepted: true, request_id }) });
  act(() => first.onmessage?.(reply("stale")));
  act(() => first.onclose?.({ code: 4001 }));
  act(() => replacement.onmessage?.(reply("current")));
  await expect(next).resolves.toMatchObject({ requestId: "current" });
  expect(frames(replacement).map(f => f.type)).toEqual(["send_message", "ping"]);
  pong(replacement, frames(replacement)[1].probe_id);
  advance(30_000);
  expect(useSessionStore.getState()).toMatchObject({ connected: true, token: "first" });
  expect(Socket.instances).toHaveLength(2);
});
