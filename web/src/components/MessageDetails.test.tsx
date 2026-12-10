import { useLayoutEffect, useRef } from "react";
import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import type { StateCreator } from "zustand";
import { MessageDetails } from "./MessageDetails";
import { AcpCompactionSummary } from "./AcpCompactionSummary";
import { QuestionPrompt } from "./QuestionPrompt";
import { useSessionStore, type Message, type PendingQuestion } from "../stores/sessionStore";

const subscriptions = vi.hoisted(() => ({ active: 0 }));
vi.mock("zustand", async (importOriginal) => {
  const zustand = await importOriginal<typeof import("zustand")>();
  return { ...zustand, create: <T,>(initialize: StateCreator<T>) =>
    zustand.create<T>()((set, get, store) => {
      const subscribe = store.subscribe;
      store.subscribe = (listener) => {
        subscriptions.active++;
        const unsubscribe = subscribe(listener);
        return () => { subscriptions.active--; unsubscribe(); };
      };
      return initialize(set, get, store);
    }),
  };
});

const preview = (seq: number): Message => ({ role: "assistant", type: "text", seq,
  content: `Preview ${seq}`, body_state: "preview", detail_ref: `/api/sessions/s/messages/${seq}` });
const complete = (seq: number): Message => ({ role: "assistant", type: "text", seq, content: `Complete ${seq}` });

// Capture the committed public DOM before passive effects can clear a previous
// resource's state. Post-act queries alone would miss a first-render leak.
function CommitText({ content, commits, beforeEffects }: {
  content: string; commits: string[]; beforeEffects?: (element: HTMLElement) => void;
}) {
  const element = useRef<HTMLParagraphElement>(null);
  useLayoutEffect(() => {
    const root = element.current!.parentElement!;
    commits.push(root.textContent ?? "");
    beforeEffects?.(root);
  });
  return <p ref={element}>{content}</p>;
}
function Subject({ message, commits, beforeEffects, sessionId = "s" }: {
  message: Message; commits: string[]; beforeEffects?: (element: HTMLElement) => void; sessionId?: string;
}) {
  return <MessageDetails sessionId={sessionId} message={message}>{(shown) =>
    <CommitText content={String(shown.content)} commits={commits} beforeEffects={beforeEffects} />}</MessageDetails>;
}

beforeEach(() => useSessionStore.setState({ token: "detail-reader", accountGeneration: 1,
  messages: {}, messageWindows: { s: Symbol("original window") } }));
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it("leaves inline rows unsubscribed and retires their reader when they stop being previews", async () => {
  let finish!: (response: Response) => void;
  const fetch = vi.fn((_input: RequestInfo | URL, _init?: RequestInit) => new Promise<Response>((resolve) => { finish = resolve; }));
  vi.stubGlobal("fetch", fetch);
  const commits: string[] = [];
  const row = preview(1);
  const inline = { ...row, body_state: "inline" as const, content: "Inline message" };
  const before = subscriptions.active;
  const view = render(<Subject message={inline} commits={commits} />);
  const body = view.getByText("Inline message");
  expect(subscriptions.active - before).toBe(0);
  expect(fetch).toHaveBeenCalledTimes(0);

  view.rerender(<Subject message={row} commits={commits} />);
  expect(view.getByText("Preview 1")).toBe(body);
  expect(subscriptions.active - before).toBeGreaterThan(0);
  expect(fetch).toHaveBeenCalledTimes(0);
  fireEvent.click(view.getByRole("button", { name: "View full message" }));
  expect(fetch).toHaveBeenCalledTimes(1);
  const signal = fetch.mock.calls[0][1]!.signal!;

  view.rerender(<Subject message={inline} commits={commits} />);
  expect(view.getByText("Inline message")).toBe(body);
  expect(subscriptions.active - before).toBe(0);
  expect(signal.aborted).toBe(true);
  await act(async () => { finish(Response.json(complete(1))); });
  view.rerender(<Subject message={row} commits={commits} />);
  expect(view.getByText("Preview 1")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("cancels the first preview read synchronously if its window changes during the opening commit", async () => {
  let finish!: (response: Response) => void;
  const fetch = vi.fn((_input: RequestInfo | URL, _init?: RequestInit) => new Promise<Response>((resolve) => { finish = resolve; }));
  vi.stubGlobal("fetch", fetch);
  const commits: string[] = [];
  const view = render(<Subject message={complete(1)} commits={commits} />);
  let opened = false;
  view.rerender(<Subject message={preview(1)} commits={commits} beforeEffects={(element) => {
    if (opened) return;
    opened = true;
    element.querySelector<HTMLButtonElement>("button")!.click();
    const signal = fetch.mock.calls[0][1]!.signal!;
    expect(signal.aborted).toBe(false);
    useSessionStore.getState().setMessages("s", [complete(100)]);
    expect(signal.aborted).toBe(true);
  }} />);
  expect(fetch).toHaveBeenCalledTimes(1);
  await act(async () => { finish(Response.json(complete(1))); });
  expect(view.getByText("Preview 1")).toBeVisible();
  expect(view.queryByRole("status")).not.toBeInTheDocument();
  expect(view.getByRole("button", { name: "View full message" })).toBeEnabled();
});

it("keeps the new session's first full read through an unrelated store update during its opening commit", async () => {
  useSessionStore.setState((state) => ({ messageWindows: { ...state.messageWindows, other: Symbol("other window") } }));
  let finish!: (response: Response) => void;
  const fetch = vi.fn((_input: RequestInfo | URL, _init?: RequestInit) => new Promise<Response>((resolve) => { finish = resolve; }));
  vi.stubGlobal("fetch", fetch);
  const commits: string[] = [];
  const view = render(<Subject message={preview(1)} commits={commits} />);
  let opened = false;
  view.rerender(<Subject sessionId="other" message={{ ...preview(2), detail_ref: "/api/sessions/other/messages/2" }}
    commits={commits} beforeEffects={(element) => {
      if (opened) return;
      opened = true;
      element.querySelector<HTMLButtonElement>("button")!.click();
      useSessionStore.setState((state) => ({ sidebarCollapsed: !state.sidebarCollapsed }));
    }} />);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][0]).toBe("/api/sessions/other/messages/2?view=browser");
  expect(fetch.mock.calls[0][1]!.signal!.aborted).toBe(false);
  await act(async () => { finish(Response.json(complete(2))); });
  expect(view.getByText("Complete 2")).toBeVisible();
});

it.each(["success", "failure", "loading"])("hides all of the old resource's %s state on the first new render", async (state) => {
  let finish!: (response: Response) => void;
  const fetch = vi.fn().mockImplementation(() => new Promise<Response>((resolve) => { finish = resolve; }));
  vi.stubGlobal("fetch", fetch);
  const commits: string[] = [];
  const view = render(<Subject message={preview(1)} commits={commits} />);
  fireEvent.click(view.getByRole("button", { name: "View full message" }));
  expect(view.getByRole("status")).toHaveTextContent("Loading full message");
  if (state !== "loading") await act(async () => {
    finish(state === "success" ? Response.json(complete(1)) : new Response("Unavailable", { status: 503 }));
  });
  if (state === "success") expect(view.getByText("Complete 1")).toBeVisible();
  if (state === "failure") expect(view.getByRole("alert")).toHaveTextContent("503");
  commits.length = 0;
  view.rerender(<Subject message={preview(2)} commits={commits} />);
  expect(commits[0]).toContain("Preview 2");
  expect(commits[0]).not.toMatch(/Complete 1|503|Loading full message/);
  expect(view.getByRole("button", { name: "View full message" })).toBeEnabled();
  expect(fetch).toHaveBeenCalledTimes(1);
  if (state === "loading") await act(async () => { finish(Response.json(complete(1))); });
  expect(view.queryByText("Complete 1")).not.toBeInTheDocument();
});

it.each(["success", "failure"])("keeps the new read through old cleanup and a late old %s", async (outcome) => {
  const responses: ((response: Response) => void)[] = [];
  const fetch = vi.fn((_input: RequestInfo | URL, _init?: RequestInit) => new Promise<Response>((resolve) => { responses.push(resolve); }));
  vi.stubGlobal("fetch", fetch);
  const commits: string[] = [];
  const view = render(<Subject message={preview(1)} commits={commits} />);
  fireEvent.click(view.getByRole("button", { name: "View full message" }));
  let opened = false;
  view.rerender(<Subject message={preview(2)} commits={commits} beforeEffects={(element) => {
    if (opened) return;
    opened = true;
    // Drive the rendered public control before predecessor passive cleanup.
    element.querySelector<HTMLButtonElement>("button")!.click();
  }} />);
  expect(responses).toHaveLength(2);
  const signal = fetch.mock.calls[1][1]!.signal!;
  expect(signal.aborted, "A's cleanup cannot abort B's already started read").toBe(false);
  await act(async () => { responses[0](outcome === "success" ? Response.json(complete(1)) : new Response("Old failure", { status: 503 })); });
  expect(view.getByRole("status")).toHaveTextContent("Loading full message");
  expect(view.queryByRole("alert")).not.toBeInTheDocument();
  expect(view.queryByText("Complete 1")).not.toBeInTheDocument();
  await act(async () => { responses[1](Response.json(complete(2))); });
  expect(view.getByText("Complete 2")).toBeVisible();
  expect(view.queryByRole("status")).not.toBeInTheDocument();
});

it("revokes an old read synchronously when its store window changes before React commit", async () => {
  let finish!: (response: Response) => void;
  const fetch = vi.fn((_input: RequestInfo | URL, _init?: RequestInit) => new Promise<Response>((resolve) => { finish = resolve; }));
  vi.stubGlobal("fetch", fetch);
  const commits: string[] = [];
  const view = render(<Subject message={preview(1)} commits={commits} />);
  fireEvent.click(view.getByRole("button", { name: "View full message" }));
  const signal = fetch.mock.calls[0][1]!.signal!;
  await act(async () => {
    useSessionStore.getState().setMessages("s", [complete(100)]);
    // No React commit/effect has run at this point.
    expect(signal.aborted).toBe(true);
    finish(Response.json(complete(1)));
  });
  expect(view.getByText("Preview 1")).toBeVisible();
  expect(view.queryByText("Complete 1")).not.toBeInTheDocument();
  expect(view.queryByRole("status")).not.toBeInTheDocument();
  fireEvent.click(view.getByRole("button", { name: "View full message" }));
  await act(async () => { finish(Response.json(complete(1))); });
  expect(view.getByText("Complete 1")).toBeVisible();
});

it("keeps a valid full read and body through continuous window updates without another GET", async () => {
  useSessionStore.getState().setMessages("s", [preview(1)]);
  const original = useSessionStore.getState().messageWindows.s;
  let finish!: (response: Response) => void;
  const fetch = vi.fn((_input: RequestInfo | URL, _init?: RequestInit) => new Promise<Response>((resolve) => { finish = resolve; }));
  vi.stubGlobal("fetch", fetch);
  const view = render(<Subject message={preview(1)} commits={[]} />);
  fireEvent.click(view.getByRole("button", { name: "View full message" }));
  act(() => useSessionStore.getState().setMessages("s", [preview(1), complete(2)]));
  expect(useSessionStore.getState().messageWindows.s).toBe(original);
  expect(fetch.mock.calls[0][1]!.signal!.aborted).toBe(false);
  await act(async () => { finish(Response.json(complete(1))); });
  act(() => useSessionStore.getState().setMessages("s", [preview(1), complete(2), complete(3)]));
  expect(view.getByText("Complete 1")).toBeVisible();
  fireEvent.click(view.getByRole("button", { name: "Show preview" }));
  fireEvent.click(view.getByRole("button", { name: "View full message" }));
  expect(view.getByText("Complete 1")).toBeVisible();
  expect(fetch).toHaveBeenCalledTimes(1);
});

it.each(["reference", "session", "account", "window"])("never fills a new %s resource with an already loaded body", async (boundary) => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json(complete(1))));
  const commits: string[] = [];
  const view = render(<Subject message={preview(1)} commits={commits} />);
  fireEvent.click(view.getByRole("button", { name: "View full message" }));
  expect(await view.findByText("Complete 1")).toBeVisible();
  commits.length = 0;
  if (boundary === "reference") view.rerender(<Subject message={{ ...preview(1), detail_ref: undefined }} commits={commits} />);
  else if (boundary === "session") view.rerender(<Subject sessionId="other" message={{ ...preview(1), detail_ref: "/api/sessions/other/messages/1" }} commits={commits} />);
  else act(() => {
    if (boundary === "account") useSessionStore.setState({ accountGeneration: 2 });
    else useSessionStore.getState().setMessages("s", [complete(100)]);
  });
  expect(commits[0]).toContain("Preview 1");
  expect(commits[0]).not.toContain("Complete 1");
  expect(view.queryByText("Complete 1")).not.toBeInTheDocument();
});

it("leaves non-preview questions and unreferenced compaction rows without detail reader subscriptions", () => {
  const question: PendingQuestion = {
    question_id: "q-inline", request_id: "req", attempt_id: "att",
    questions: [{ question: "Proceed?" }], interaction_policy: "human", wait_mode: "blocking", snoozed: false,
  };
  const previewQuestion: PendingQuestion = {
    ...question, question_id: "q-preview", questions: [], message_seq: 4, body_state: "preview",
    detail_ref: "/api/sessions/s/messages/4",
  };
  useSessionStore.setState({ pendingQuestions: { s: [question] } });
  const beforeInline = subscriptions.active;
  const qView = render(<QuestionPrompt sessionId="s" question={question} onSubmit={vi.fn()} />);
  const inlineCount = subscriptions.active - beforeInline;
  qView.rerender(<QuestionPrompt sessionId="s" question={previewQuestion} onSubmit={vi.fn()} />);
  expect(subscriptions.active - beforeInline).toBeGreaterThan(inlineCount);
  qView.rerender(<QuestionPrompt sessionId="s" question={question} onSubmit={vi.fn()} />);
  expect(subscriptions.active - beforeInline).toBe(inlineCount);
  qView.unmount();

  const source = { kind: "acp" as const, session_id: "native", root_session_id: "root", connection_generation: "1" };
  const baseCompaction = {
    compaction_id: "c1", during_resume: false, mode: "update" as const, status: "completed",
    summary: [{ type: "text", text: "Trimmed" }],
  };
  const noRefView = {
    key: "c1",
    records: [{
      seq: 5, role: "system" as const, type: "native_compaction" as const, body_state: "preview" as const,
      compaction: baseCompaction, detail_ref: "/api/sessions/other/messages/99",
      runtime_metadata: { request_id: "req", attempt_id: "att", record: { version: 1 as const, source } },
    }],
  };
  const beforeNoRef = subscriptions.active;
  const cView = render(<AcpCompactionSummary sessionId="s" view={noRefView} />);
  const noRefCount = subscriptions.active - beforeNoRef;
  cView.rerender(<AcpCompactionSummary sessionId="s" view={{
    ...noRefView,
    records: [{ ...noRefView.records[0], detail_ref: "/api/sessions/s/messages/5" }],
  }} />);
  expect(subscriptions.active - beforeNoRef).toBeGreaterThan(noRefCount);
});
