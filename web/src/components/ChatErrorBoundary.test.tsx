import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { VirtuosoMockContext } from "react-virtuoso";
import { ChatErrorBoundary, safeRawText } from "./ChatErrorBoundary";
import { ChatTranscript } from "./ChatTranscript";
import { mockChatViewport } from "./chatViewport.test-support";
import { useSessionStore, type Message, type SessionInfo, type StreamingItem } from "../stores/sessionStore";

const session = {
  id: "err-session", name: "Error Test", status: "idle", backend: "codex",
  created_at: "2027-01-01", working_dir: "/tmp",
} as SessionInfo;

beforeEach(() => {
  mockChatViewport();
  vi.spyOn(console, "error").mockImplementation(() => {});
  vi.stubGlobal("fetch", vi.fn(async () => Response.json([])));
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText: vi.fn(async () => {}) },
  });
  useSessionStore.setState({
    ...useSessionStore.getInitialState(),
    token: "tok-err",
    sessions: [session],
    activeSessionId: session.id,
    messages: {},
    dispatchStates: {
      [session.id]: { generation: "g1", revision: 0, paused: false, active_request_id: null, active_operation: null, items: [] },
    },
    lastAppliedSeq: { [session.id]: 1 },
    messageWindows: { [session.id]: Symbol() },
  });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("keeps persistent error inside alert until fault clears, hides copy when no raw text, and resets on key change", async () => {
  let shouldThrow = true;
  function Flaky() {
    if (shouldThrow) throw new Error("boom");
    return <div>Recovered content</div>;
  }

  const { rerender } = render(
    <ChatErrorBoundary resetKey="s1:m1" rawText={undefined}>
      <Flaky />
    </ChatErrorBoundary>
  );
  const alert = screen.getByRole("alert");
  expect(alert).toBeVisible();
  expect(screen.queryByRole("button", { name: "Copy raw text" })).toBeNull();

  // Persistent failure stays in alert with 0 fetch calls
  const fetchSpy = vi.mocked(fetch);
  fetchSpy.mockClear();
  fireEvent.click(screen.getByRole("button", { name: "Retry display" }));
  expect(screen.getByRole("alert")).toBeVisible();
  expect(fetchSpy).not.toHaveBeenCalled();

  // Clearing fault and clicking Retry display recovers
  shouldThrow = false;
  fireEvent.click(screen.getByRole("button", { name: "Retry display" }));
  expect(screen.getByText("Recovered content")).toBeVisible();

  // Copy raw text works when present, and resetKey change clears error state automatically
  shouldThrow = true;
  rerender(
    <ChatErrorBoundary resetKey="s1:m2" rawText="Original raw body">
      <Flaky />
    </ChatErrorBoundary>
  );
  expect(screen.getByRole("alert")).toBeVisible();
  fireEvent.click(screen.getByRole("button", { name: "Copy raw text" }));
  await waitFor(() => expect(navigator.clipboard.writeText).toHaveBeenCalledWith("Original raw body"));

  shouldThrow = false;
  rerender(
    <ChatErrorBoundary resetKey="s2:m2" rawText="Original raw body">
      <Flaky />
    </ChatErrorBoundary>
  );
  expect(screen.getByText("Recovered content")).toBeVisible();
});

it("isolates a throwing saved message row while keeping outer key, timestamp, and sibling messages intact", () => {
  const circular: Record<string, unknown> = {};
  circular.self = circular;
  const throwing: Message = {
    seq: 1, role: "assistant", type: "tool_approval_request",
    content: "Bad approval", created_at: "2027-01-01T12:00:00Z",
    tool_input: circular,
  };
  const healthy: Message = {
    seq: 2, role: "assistant", type: "text",
    content: "Healthy sibling reply", created_at: "2027-01-01T12:01:00Z",
  };
  useSessionStore.setState({
    messages: { [session.id]: [throwing, healthy] },
    lastAppliedSeq: { [session.id]: 2 },
  });

  render(
    <VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
      <ChatTranscript
        sessionId={session.id}
        session={session}
        restoreInputDisabled={false}
        answerQuestion={vi.fn()}
      />
    </VirtuosoMockContext.Provider>
  );

  const badRow = document.querySelector('[data-message-key="message:1"]');
  expect(badRow).not.toBeNull();
  expect(badRow!.querySelector('[role="alert"]')).not.toBeNull();
  expect(badRow!.querySelector(".message-time")).not.toBeNull();
  expect(screen.getByText("Healthy sibling reply")).toBeInTheDocument();
});

it("isolates a throwing streaming block and resets when next turn reuses the same block key", () => {
  const running = { ...session, status: "running" as const };
  const badObj = { get content() { throw new Error("nope"); } };
  expect(safeRawText({ content: "Streaming bad" })).toBe("Streaming bad");
  expect(safeRawText(badObj)).toBeUndefined();

  // Trigger a render-time throw inside MessageBubble for block-1 only
  let throwForBadBlock = true;
  const badItem: StreamingItem = {
    kind: "thinking",
    runtime_metadata: { request_id: "r1", attempt_id: "a1" },
    get content(): string {
      if (throwForBadBlock) throw new Error("boom in stream block");
      return "Clean next turn block";
    },
  };

  useSessionStore.setState({
    sessions: [running],
    streamingText: { [session.id]: { content: "Healthy stream text" } },
    streamingItems: {
      [session.id]: { "block-1": badItem },
    },
  });

  const { rerender } = render(
    <VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
      <ChatTranscript
        sessionId={session.id}
        session={running}
        restoreInputDisabled={false}
        answerQuestion={vi.fn()}
      />
    </VirtuosoMockContext.Provider>
  );

  expect(screen.getByText("Healthy stream text")).toBeInTheDocument();
  expect(document.querySelector('[data-live-output="block-1"] [role="alert"]')).not.toBeNull();

  // Turn ends and next turn starts reusing block-1 cleanly
  throwForBadBlock = false;
  act(() => {
    useSessionStore.setState({ sessions: [session], streamingItems: {} });
  });
  rerender(
    <VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
      <ChatTranscript sessionId={session.id} session={session} restoreInputDisabled={false} answerQuestion={vi.fn()} />
    </VirtuosoMockContext.Provider>
  );
  act(() => {
    useSessionStore.setState({
      sessions: [running],
      streamingItems: {
        [session.id]: {
          "block-1": { content: "Clean next turn block", runtime_metadata: { request_id: "r2", attempt_id: "a2" } },
        },
      },
    });
  });
  rerender(
    <VirtuosoMockContext.Provider value={{ viewportHeight: 600, itemHeight: 80 }}>
      <ChatTranscript sessionId={session.id} session={running} restoreInputDisabled={false} answerQuestion={vi.fn()} />
    </VirtuosoMockContext.Provider>
  );
  expect(screen.getByText("Clean next turn block")).toBeInTheDocument();
});
