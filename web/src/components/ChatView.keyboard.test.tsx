import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { VirtuosoMockContext } from "react-virtuoso";
import { ChatView } from "./ChatView";
import { Popover } from "./ui/popover";
import { mockChatViewport } from "./chatViewport.test-support";
import { useSessionStore, type SessionInfo } from "../stores/sessionStore";

const a = { id: "key-a", name: "A", status: "running", backend: "codex", working_dir: "/tmp", created_at: "now" } as SessionInfo;
const b = { ...a, id: "key-b", name: "B" };
const dispatch = { generation: "service", revision: 2, paused: false, items: [], active_request_id: "r",
  active_operation: "message" as const, stop_target: { kind: "request" as const, revision: 1, request_id: "r", attempt_id: "a" } };
beforeEach(() => {
  mockChatViewport();
  useSessionStore.getState().setToken("");
  useSessionStore.getState().setToken("key-test");
  useSessionStore.setState({ mainView: "chat", activeSessionId: a.id, sessions: [a, b], archivedSessions: [], agents: [], messages: {},
    pendingQuestions: {}, streamingText: {}, dispatchStates: { [a.id]: dispatch }, dispatchUnavailable: {}, pendingForks: {}, credentials: [] });
  vi.stubGlobal("fetch", vi.fn(async (url: unknown) => Response.json(String(url).endsWith("/submissions") ? { items: [], next_cursor: null } : [])));
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });
async function mount(extra?: React.ReactNode, sendMessage = vi.fn()) {
  const interrupt = vi.fn();
  await act(async () => { render(<VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
    <ChatView sendMessage={sendMessage} interrupt={interrupt} answerQuestion={vi.fn()} connected onToggleSidebar={vi.fn()} onOpenSchedules={vi.fn()} />
    {extra}
  </VirtuosoMockContext.Provider>); });
  expect(screen.getByRole("button", { name: "Stop" })).toBeVisible();
  return interrupt;
}

it.each(["hidden", "composing", "229", "consumed"])("does not stop the running chat for a %s Escape", async cause => {
  const interrupt = await mount();
  const input = screen.getByRole("textbox");
  fireEvent.change(input, { target: { value: "Keep this draft" } });
  if (cause === "hidden") act(() => useSessionStore.setState({ mainView: "schedules" }));
  const event = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true,
    isComposing: cause === "composing", keyCode: cause === "229" ? 229 : 27 });
  if (cause === "consumed") event.preventDefault();
  fireEvent(input, event);
  expect(interrupt).not.toHaveBeenCalled();
  expect(input).toHaveValue("Keep this draft");
});

it("ignores Escape while a different conversation is taking the foreground", async () => {
  const interrupt = await mount();
  act(() => {
    useSessionStore.setState({ activeSessionId: b.id });
    window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", cancelable: true }));
  });
  expect(interrupt).not.toHaveBeenCalled();
});

it.each(["button", "Escape"])("binds %s to the displayed idle host before a new request renders", async action => {
  const held = { ...dispatch, active_request_id: null, active_operation: null,
    stop_target: { ...dispatch.stop_target, kind: "claude_host" as const } };
  useSessionStore.setState({ sessions: [{ ...a, backend: "claude-code", status: "idle" }], dispatchStates: { [a.id]: held } });
  const interrupt = await mount();
  expect(screen.getByText(/remaining Claude work/)).toBeVisible();
  const button = screen.getByRole("button", { name: "Stop" });
  act(() => {
    useSessionStore.setState({ dispatchStates: { [a.id]: { ...dispatch, revision: 3 } } });
    if (action === "button") button.click();
    else window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", cancelable: true }));
  });
  expect(interrupt).toHaveBeenCalledExactlyOnceWith(a.id, held, expect.any(Number));
});

it("dismisses hovered send details before Escape can interrupt the active turn", async () => {
  const interrupt = await mount();
  const input = screen.getByRole("textbox");
  act(() => input.focus());
  fireEvent.pointerOver(screen.getByRole("button", { name: "Send action details" }), { pointerType: "mouse" });
  expect(screen.getByRole("tooltip")).toHaveTextContent(/^Queue message$/);
  fireEvent.keyDown(input, { key: "Escape" });
  expect(interrupt).not.toHaveBeenCalled();
  expect(screen.queryByRole("tooltip")).toBeNull();
  fireEvent.keyDown(input, { key: "Escape", repeat: true });
  expect(interrupt).not.toHaveBeenCalled();
  fireEvent.keyUp(input, { key: "Escape" });
  fireEvent.keyDown(input, { key: "Escape" });
  expect(interrupt).toHaveBeenCalledExactlyOnceWith(a.id, dispatch, expect.any(Number));
});

it("consumes the same Escape that closes a form popover", async () => {
  const close = vi.fn();
  const interrupt = await mount(<Popover open onClose={close} label="Foreground form" trigger={<button>Open form</button>}><button>Inside form</button></Popover>);
  fireEvent.keyDown(screen.getByRole("button", { name: "Inside form" }), { key: "Escape" });
  expect(close).toHaveBeenCalledTimes(1);
  expect(interrupt).not.toHaveBeenCalled();
});

it.each(["textbox", "option"])("dismisses hovered send details before the slash menu with focus on the %s", async role => {
  const send = vi.fn();
  const close = vi.fn();
  const interrupt = await mount(
    <Popover open onClose={close} label="Other panel" trigger={<button>Open</button>}>Background</Popover>,
    send,
  );
  const input = screen.getByRole("textbox");
  fireEvent.change(input, { target: { value: "/mo" } });
  const focused = screen.getByRole(role);
  act(() => focused.focus());
  fireEvent.pointerOver(screen.getByRole("button", { name: "Send action details" }), { pointerType: "mouse" });
  fireEvent.keyDown(focused, { key: "Escape", isComposing: true });
  expect(screen.getByRole("tooltip")).toBeVisible();
  expect(screen.getByRole("listbox")).toBeVisible();
  expect(focused).toHaveFocus();

  fireEvent.keyDown(focused, { key: "Escape" });
  expect(screen.queryByRole("tooltip")).toBeNull();
  expect(screen.getByRole("listbox")).toBeVisible();
  expect(focused).toHaveFocus();
  expect(send).not.toHaveBeenCalled();
  expect(interrupt).not.toHaveBeenCalled();

  fireEvent.keyDown(focused, { key: "Escape", repeat: true });
  expect(screen.getByRole("listbox")).toBeVisible();
  expect(focused).toHaveFocus();
  fireEvent.keyUp(focused, { key: "Escape" });
  fireEvent.keyDown(focused, { key: "Escape" });
  expect(screen.queryByRole("listbox")).toBeNull();
  expect(input).toHaveFocus();
  expect(input).toHaveValue("/mo");
  expect(close).not.toHaveBeenCalled();
  expect(send).not.toHaveBeenCalled();
  expect(interrupt).not.toHaveBeenCalled();
});

it("dismisses the slash menu from a focused option and returns focus without stopping the turn", async () => {
  const interrupt = await mount();
  const input = screen.getByRole("textbox");
  fireEvent.change(input, { target: { value: "/mo" } });
  const option = screen.getByRole("option");
  act(() => option.focus());
  expect(option).toHaveFocus();

  fireEvent.keyDown(option, { key: "Escape" });
  expect(screen.queryByRole("listbox")).toBeNull();
  expect(input).toHaveFocus();
  expect(interrupt).not.toHaveBeenCalled();

  fireEvent.keyDown(input, { key: "Escape" });
  expect(interrupt).toHaveBeenCalledExactlyOnceWith(a.id, dispatch, expect.any(Number));
});

it("dismisses the slash menu from the textarea and protects IME Escape", async () => {
  const interrupt = await mount();
  const input = screen.getByRole("textbox");
  act(() => input.focus());
  fireEvent.change(input, { target: { value: "/mo" } });
  expect(screen.getByRole("listbox")).toBeVisible();

  for (const ime of [{ isComposing: true, keyCode: 27 }, { isComposing: false, keyCode: 229 }]) {
    fireEvent(input, new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true, ...ime }));
    expect(screen.getByRole("listbox")).toBeVisible();
    expect(interrupt).not.toHaveBeenCalled();
  }

  fireEvent.keyDown(input, { key: "Escape" });
  expect(screen.queryByRole("listbox")).toBeNull();
  expect(input).toHaveFocus();
  expect(interrupt).not.toHaveBeenCalled();
});

it("does not dismiss the background slash menu when a dialog holds foreground Escape", async () => {
  const close = vi.fn();
  const interrupt = await mount(
    <div role="dialog" aria-label="Foreground modal">
      <button onClick={close}>Close modal</button>
    </div>
  );
  const input = screen.getByRole("textbox");
  fireEvent.change(input, { target: { value: "/mo" } });
  expect(screen.getByRole("listbox")).toBeVisible();

  const event = new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true });
  fireEvent(screen.getByRole("button", { name: "Close modal" }), event);
  expect(event.defaultPrevented).toBe(false);
  expect(screen.getByRole("listbox")).toBeVisible();
  expect(interrupt).not.toHaveBeenCalled();
});

it("closes ForkDialog on Escape while running without interrupting the active request", async () => {
  const originalFetch = vi.mocked(globalThis.fetch).getMockImplementation()!;
  vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url);
    if (path.includes("/messages")) return Response.json({ messages: [], next_before_seq: null });
    return originalFetch(url, init);
  }));
  const interrupt = await mount();
  const input = screen.getByRole("textbox");
  fireEvent.change(input, { target: { value: "/rewind" } });
  fireEvent.click(screen.getByRole("button", { name: "Open rewind dialog" }));

  const dialog = await screen.findByRole("dialog");
  expect(dialog).toHaveAttribute("data-testid", "fork-dialog");
  expect(dialog).toHaveAttribute("aria-modal", "true");

  for (const ime of [{ isComposing: true, keyCode: 27 }, { isComposing: false, keyCode: 229 }]) {
    fireEvent(dialog, new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true, ...ime }));
  }
  expect(screen.getByRole("dialog")).toBeVisible();
  expect(interrupt).not.toHaveBeenCalled();

  fireEvent.keyDown(dialog, { key: "Escape" });
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(interrupt).not.toHaveBeenCalled();

  // Once the dialog is gone, foreground Escape returns to stopping the active request.
  fireEvent.keyDown(document.body, { key: "Escape" });
  expect(interrupt).toHaveBeenCalledExactlyOnceWith(a.id, dispatch, expect.any(Number));
});

it("consumes overlay/body Escape for ForkDialog while running without interrupting", async () => {
  const originalFetch = vi.mocked(globalThis.fetch).getMockImplementation()!;
  vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    const path = String(url);
    if (path.includes("/messages")) return Response.json({ messages: [], next_before_seq: null });
    return originalFetch(url, init);
  }));
  const interrupt = await mount();
  const input = screen.getByRole("textbox");
  fireEvent.change(input, { target: { value: "/rewind" } });
  fireEvent.click(screen.getByRole("button", { name: "Open rewind dialog" }));

  expect(await screen.findByTestId("fork-dialog")).toBeVisible();
  fireEvent.keyDown(document.body, { key: "Escape" });
  expect(screen.queryByTestId("fork-dialog")).toBeNull();
  expect(interrupt).not.toHaveBeenCalled();
});

it("dismisses the send-action tooltip before a slash menu opened earlier", async () => {
  const interrupt = await mount();
  const input = screen.getByRole("textbox");
  fireEvent.change(input, { target: { value: "/" } });
  expect(screen.getByRole("listbox", { name: "Slash commands" })).toBeVisible();

  fireEvent.pointerOver(screen.getByRole("button", { name: "Send action details" }), { pointerType: "mouse" });
  expect(screen.getByRole("tooltip")).toBeVisible();

  fireEvent.keyDown(input, { key: "Escape" });
  expect(screen.queryByRole("tooltip")).toBeNull();
  expect(screen.getByRole("listbox", { name: "Slash commands" })).toBeVisible();
  expect(interrupt).not.toHaveBeenCalled();

  fireEvent.keyDown(input, { key: "Escape" });
  expect(screen.queryByRole("listbox", { name: "Slash commands" })).toBeNull();
  expect(interrupt).not.toHaveBeenCalled();
});
