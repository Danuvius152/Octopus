import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { refreshDelegations } from "../lib/delegationReads";
import { sessions } from "../lib/sessionList";
import { deferred } from "../test-support/deferred";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { BgTaskChip } from "./BgTaskChip";
import { AgentDelegationRequestCard } from "./AgentDelegationRequestCard";
import { SessionAuxiliaryNotice } from "./SessionAuxiliaryNotice";
import { useSessionStore, type BgTask, type Delegation, type Message } from "../stores/sessionStore";

const background = { id: "task", session_id: "s1", status: "running", command: "original", description: null, started_at: "start", completed_at: null,
  output_preview: "", has_output: false, preview_truncated: false, exit_code: null } satisfies BgTask;
const delegation: Delegation = { delegation_id: "child", parent_session_id: "s1", work_id: "task", state: "running",
  sub_session_id: "child", target_agent_id: "vera", target_agent_name: "Vera", request: "Original delegation",
  created_at: "now", finished_at: null, error: null };
const request: Message = { role: "assistant", type: "tool_use", tool_name: "mcp__ask_agent__ask", tool_use_id: "call",
  runtime_metadata: { request_id: "request", attempt_id: "attempt", tool_call_id: "call" } };
const receipt = (work: string): Message => ({ role: "tool", type: "tool_result", tool_use_id: "call",
  runtime_metadata: { request_id: "request", attempt_id: "attempt", tool_call_id: "call",
    receipt: { kind: "delegation", delegation_id: "child", work_id: work } } });
const kinds = ["background", "delegation"] as const;
type Kind = typeof kinds[number];
const card = (kind: Kind, identity = "task") => kind === "background" ? <BgTaskChip sessionId="s1" taskId={identity} />
  : <AgentDelegationRequestCard sessionId="s1" message={request} agentName="Vera" request="Original delegation" files={undefined} />;
const cancelButton = (kind: Kind) => screen.getByTitle(kind === "background" ? "Cancel this background task" : "Cancel delegation");
const state = (kind: Kind) => {
  const store = useSessionStore.getState();
  return kind === "background" ? store.bgTasks.s1[0].status : store.delegations.s1[0].state;
};

beforeEach(() => {
  useSessionStore.setState(useSessionStore.getInitialState(), true);
  useSessionStore.setState({ token: "token", activeSessionId: "s1", dispatchGeneration: "service",
    bgTasks: { s1: [background] }, delegations: { s1: [delegation] }, messages: { s1: [request, receipt("task")] } });
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

const refreshButton = () => screen.getByRole("button", { name: "Refresh status" });
const accepted = (kind: Kind) => kind === "background" ? { cancelled: true, task_id: background.id }
  : { ...delegation, state: "cancelled" };

it.each([
  [{ cancelled: false, task_id: "task" }, "No cancellation signal was sent."],
  [{ cancelled: true, task_id: "different" }, "Cancellation result is unconfirmed."],
  [{ task_id: "task" }, "Cancellation result is unconfirmed."],
] as const)("does not infer BG cancellation from HTTP success alone (%j)", async (receipt, message) => {
  const fetcher = vi.fn().mockResolvedValueOnce(Response.json(receipt))
    .mockResolvedValueOnce(Response.json(background));
  vi.stubGlobal("fetch", fetcher);
  render(card("background"));
  await act(async () => fireEvent.click(cancelButton("background")));
  expect(screen.getByRole("alert")).toHaveTextContent(message);
  expect(screen.queryByText("Cancellation requested.")).toBeNull();
  await act(async () => fireEvent.click(refreshButton()));
  expect(fetcher.mock.calls[1][0]).toMatch(/\/s1\/bg-task-summaries\/task$/);
  expect(state("background")).toBe("running");
  expect(screen.getByRole("alert")).toHaveTextContent(message);
  expect(refreshButton()).toBeEnabled();
});

for (const kind of kinds) {
  it.each(["accepted", "unknown"])(`${kind} rechecks an %s cancellation twice without resending it`, async (result) => {
    const reads: string[] = [], posts: string[] = [], automatic: string[] = [];
    const final = result === "accepted" ? "completed" : "cancelled";
    const active = kind === "background" && result === "unknown" ? "pending" : "running";
    if (active === "pending") useSessionStore.setState({ bgTasks: { s1: [{ ...background, status: "pending" }] } });
    vi.stubGlobal("fetch", vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
      const path = new URL(String(url)).pathname;
      if (init?.method === "POST") {
        posts.push(path);
        if (result === "unknown") throw new TypeError("Connection lost");
        return Response.json(accepted(kind));
      }
      if (path.endsWith("/delegations")) {
        automatic.push(path);
        return Response.json([delegation]);
      }
      reads.push(path);
      const status = reads.length === 1 ? active : final;
      return Response.json(kind === "background" ? { ...background, status } : { ...delegation, state: status });
    }));
    const view = render(card(kind));
    await act(async () => fireEvent.click(cancelButton(kind)));
    const feedback = result === "accepted" ? "Cancellation requested." : "Cancellation result is unconfirmed.";
    expect(screen.getByRole(result === "accepted" ? "status" : "alert")).toHaveTextContent(feedback);
    expect(state(kind)).toBe(active);
    const button = refreshButton();
    await act(async () => {
      fireEvent.click(button);
      fireEvent.click(button);
    });
    view.rerender(card(kind));
    expect(state(kind)).toBe(active);
    expect(screen.getByText(feedback)).toBeTruthy();
    expect(refreshButton()).toBeEnabled();
    expect(refreshButton().textContent).toBe("");
    await act(async () => fireEvent.click(refreshButton()));
    expect(state(kind)).toBe(final);
    expect(screen.queryByText(feedback)).toBeNull();
    expect(screen.queryByText("Current status refreshed.")).toBeNull();
    expect(screen.queryByText("Refresh status")).toBeNull();
    expect(screen.queryAllByRole("button", { name: "Refresh status" })).toHaveLength(kind === "delegation" ? 1 : 0);
    const base = "/api/sessions/s1/";
    const exact = base + (kind === "background" ? "bg-task-summaries/task" : "delegations/child/rounds/task");
    expect(reads).toEqual([exact, exact]);
    expect(automatic).toEqual(kind === "background" ? [] : [base + "delegations"]);
    expect(posts).toEqual([base + (kind === "background" ? "bg-tasks/task" : "delegations/child") + "/cancel"]);
  });
}

it.each(kinds)("%s keeps one confirmation action across HTTP failures and a successful retry", async (kind) => {
  let reads = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/delegations")) return Response.json([delegation]);
    if (init?.method === "POST") return Response.json({ detail: "Round changed" }, { status: 409 });
    if (++reads === 1) return Response.json({ detail: "Try later" }, { status: 503 });
    return Response.json(kind === "background" ? background : delegation);
  }));
  render(card(kind));
  await act(async () => fireEvent.click(cancelButton(kind)));
  expect(screen.getByRole("alert")).toHaveTextContent("HTTP 409). Round changed");
  await act(async () => fireEvent.click(refreshButton()));
  expect(screen.getByText(/HTTP 503/)).toHaveTextContent("Try later");
  expect(screen.queryByRole("button", { name: "Retry task summary" })).toBeNull();
  await act(async () => fireEvent.click(refreshButton()));
  expect(screen.queryByText(/Try later/)).toBeNull();
  expect(screen.getByRole("alert")).toHaveTextContent("Round changed");
  expect(reads).toBe(2);
});

it.each(kinds)("%s retires settled feedback even on a same-render round trip", async (kind) => {
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init?: RequestInit) =>
    Response.json(init?.method === "POST" ? accepted(kind) : [delegation])));
  render(card(kind));
  await act(async () => fireEvent.click(cancelButton(kind)));
  expect(refreshButton()).toBeEnabled();
  act(() => {
    useSessionStore.getState().openManage("monitor");
    useSessionStore.getState().showChat();
  });
  expect(screen.queryByText(/Cancellation requested/)).toBeNull();
  expect(screen.queryByRole("button", { name: "Refresh status" })).toBeNull();
});

it("does not break sharing of an exact read when a former view's cancellation settles", async () => {
  const post = deferred<Response>(), read = deferred<Response>();
  let exact = 0;
  vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") return post.promise;
    if (url.endsWith("/delegations")) return Response.json([delegation]);
    exact++;
    return read.promise;
  }));
  render(card("delegation"));
  fireEvent.click(cancelButton("delegation"));
  act(() => {
    useSessionStore.getState().openManage("monitor");
    useSessionStore.getState().showChat();
  });
  const first = refreshDelegations("s1", delegation);
  await act(async () => post.resolve(Response.json({})));
  const second = refreshDelegations("s1", delegation);
  await act(async () => {
    read.resolve(Response.json(delegation));
    await Promise.all([first.done, second.done]);
  });
  expect(exact).toBe(1);
  expect(screen.queryByText(/Cancellation requested/)).toBeNull();
});

it.each(kinds)("%s suppresses duplicate clicks and keeps a newer terminal after cancel fails", async (kind) => {
  let reply!: (response: Response) => void;
  const fetcher = vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
    if (init?.method === "POST") return new Promise<Response>((resolve) => { reply = resolve; });
    if (String(url).endsWith("/delegations")) return Response.json([delegation]);
    return Response.json(kind === "background" ? { ...background, status: "completed" } : { ...delegation, state: "completed" });
  });
  vi.stubGlobal("fetch", fetcher);
  render(card(kind));
  fireEvent.click(cancelButton(kind));
  fireEvent.click(cancelButton(kind));
  expect(fetcher.mock.calls.filter(([, init]) => init?.method === "POST")).toHaveLength(1);
  await act(async () => {
    const store = useSessionStore.getState();
    if (kind === "background") store.upsertBgTask("s1", { ...background, status: "completed", delivery_disposition: "unknown", delivery_error: "Original delivery error" });
    else store.upsertDelegation("s1", { ...delegation, state: "completed", terminal_disposition: "unknown", terminal_delivery_error: "Original delivery error" });
    reply(Response.json({ detail: "Control failed after completion" }, { status: 503 }));
  });
  expect(state(kind)).toBe("completed");
  expect(screen.getByRole("alert")).toHaveTextContent("Control failed after completion");
  expect(screen.getByText(/Original delivery error/)).toBeTruthy();
  await act(async () => fireEvent.click(refreshButton()));
  const exact = kind === "background" ? "/bg-task-summaries/task" : "/delegations/child/rounds/task";
  expect(fetcher.mock.calls.filter(([url]) => String(url).endsWith(exact))).toHaveLength(1);
  expect(screen.getByRole("alert")).toHaveTextContent("HTTP 503");
  expect(state(kind)).toBe("completed");
});

for (const kind of kinds) {
  it.each(["POST", "GET"])(`${kind} clears cancellation on a live terminal before a late %s`, async (method) => {
    const late = deferred<Response>();
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/delegations")) return Response.json([delegation]);
      return init?.method === "POST" && method === "GET" ? Response.json(accepted(kind)) : late.promise;
    }));
    render(card(kind));
    await act(async () => fireEvent.click(cancelButton(kind)));
    if (method === "GET") {
      fireEvent.click(refreshButton());
      expect(refreshButton()).toBeDisabled();
    }
    act(() => {
      const store = useSessionStore.getState();
      if (kind === "background") store.upsertBgTask("s1", { ...background, status: "failed" });
      else store.upsertDelegation("s1", { ...delegation, state: "interrupted" });
    });
    await act(async () => late.resolve(Response.json(method === "POST" ? accepted(kind) : kind === "background" ? background : delegation)));
    expect(state(kind)).toBe(kind === "background" ? "failed" : "interrupted");
    expect(screen.queryByText(/Cancellation/)).toBeNull();
    if (kind === "delegation") {
      expect(refreshButton()).toBeEnabled();
      act(() => useSessionStore.getState().setDelegations("s1", []));
      expect(screen.queryByText(/Cancellation/)).toBeNull();
    } else expect(screen.queryByRole("button", { name: "Refresh status" })).toBeNull();
  });

  it.each(["connection", "account", "service", "view"])(`${kind} releases a pending GET immediately on %s change`, async (reason) => {
    const late = deferred<Response>();
    let signal!: AbortSignal;
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/delegations")) return Response.json([delegation]);
      if (init?.method === "POST") return Response.json(accepted(kind));
      signal = init!.signal!;
      return late.promise;
    }));
    render(card(kind));
    await act(async () => fireEvent.click(cancelButton(kind)));
    fireEvent.click(refreshButton());
    act(() => {
      if (reason === "account") useSessionStore.setState({ accountGeneration: 2 });
      if (reason === "service") useSessionStore.setState({ dispatchGeneration: "next" });
      if (reason === "connection") sessions.connect({ socket: {}, accountGeneration: useSessionStore.getState().accountGeneration });
      if (reason === "view") useSessionStore.getState().openManage("monitor");
      expect(signal.aborted).toBe(true);
    });
    await act(async () => late.resolve(new Response(null, { status: 503 })));
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByText(/Cancellation/)).toBeNull();
  });

  it.each([[200, "unmount"], [503, "unmount"], [200, "selection"], [503, "selection"],
    ...kind === "delegation" ? [[200, "selection with reader"], [503, "selection with reader"]] as const : []] as const)(
    `${kind} retires its control observation after %s / %s while retaining independent readers`, async (status, change) => {
      let refreshing = false;
      let reply!: (response: Response) => void;
      let signal: AbortSignal | undefined;
      vi.stubGlobal("fetch", vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
        if (init?.method === "POST") return Response.json({ detail: "Initial control failure" }, { status: 503 });
        if (!refreshing) return Response.json([delegation]);
        signal = init?.signal ?? undefined;
        return new Promise<Response>((resolve) => { reply = resolve; });
      }));
      const view = render(card(kind));
      render(<SessionAuxiliaryNotice sessionId="s1" />);
      fireEvent.click(cancelButton(kind));
      expect(await screen.findByRole("alert")).toHaveTextContent("Initial control failure");
      refreshing = true;
      fireEvent.click(screen.getByRole("button", { name: "Refresh status" }));
      // A mounted card stops observing when its page exits. Only a separate
      // reader can retain this exact request after the selection changes.
      const reader = change === "selection with reader" ? refreshDelegations("s1", delegation) : undefined;
      if (reader) expect(fetch).toHaveBeenCalledTimes(3);
      await act(async () => {
        if (change === "unmount") view.unmount();
        else useSessionStore.setState({ activeSessionId: "s2" });
      });
      const shared = !!reader;
      expect(signal?.aborted).toBe(!shared);
      const data = kind === "background" ? { ...background, status: "completed" } : { ...delegation, state: "completed" };
      await act(async () => {
        reply(status === 200 ? Response.json(data) : new Response("Old read failed", { status }));
        if (reader && status === 200) await expect(reader.done).resolves.toEqual([data]);
        if (reader && status === 503) await expect(reader.done).rejects.toThrow("HTTP 503");
      });
      expect(state(kind)).toBe(shared && status === 200 ? "completed" : "running");
      expect(screen.queryByRole("alert")).toBeNull();
      if (!shared) expect(signal?.aborted).toBe(true);
    },
  );

  it.each(["pending", "failed"])(`${kind} retires old %s feedback across a full disconnect/reconnect`, async (phase) => {
    act(() => useSessionStore.setState({ connected: true }));
    const replies: Array<(response: Response) => void> = [];
    vi.stubGlobal("fetch", vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === "POST"
      ? new Promise<Response>((resolve) => replies.push(resolve)) : Response.json([delegation])));
    render(card(kind));
    fireEvent.click(cancelButton(kind));
    try {
      if (phase === "failed") {
        await act(async () => replies[0](Response.json({ detail: "Old control error" }, { status: 503 })));
        expect(screen.getByRole("alert")).toHaveTextContent("Old control error");
      }
      act(() => useSessionStore.setState({ connected: false }));
      act(() => useSessionStore.setState({ connected: true }));
      expect(cancelButton(kind)).toBeEnabled();
      expect(screen.queryByRole("alert")).toBeNull();
      fireEvent.click(cancelButton(kind));
      expect(replies).toHaveLength(2);
      await act(async () => replies[1](Response.json(accepted(kind))));
      await act(async () => replies[0](Response.json({ detail: "Late old error" }, { status: 503 })));
      expect(screen.queryByRole("alert")).toBeNull();
      expect(screen.getByRole("status")).toHaveTextContent("Cancellation requested");
    } finally {
      await act(async () => replies.forEach((reply) => reply(Response.json({}))));
    }
  });

  it.each(["account", "service", "session", "identity", "unmount"])(`${kind} discards feedback after %s changes`, async (change) => {
    let reply!: (response: Response) => void;
    vi.stubGlobal("fetch", vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => init?.method === "POST"
      ? new Promise<Response>((resolve) => { reply = resolve; }) : Response.json([delegation])));
    const view = render(card(kind));
    fireEvent.click(cancelButton(kind));
    await act(async () => {
      if (change === "account") useSessionStore.setState({ accountGeneration: useSessionStore.getState().accountGeneration + 1, token: "new-token" });
      if (change === "service") useSessionStore.setState({ dispatchGeneration: "new-service" });
      if (change === "session") useSessionStore.setState({ activeSessionId: "s2" });
      if (change === "identity") {
        useSessionStore.setState({ bgTasks: { s1: [{ ...background, id: "new-task" }] },
          delegations: { s1: [{ ...delegation, work_id: "new-task" }] }, messages: { s1: [request, receipt("new-task")] } });
        view.rerender(card(kind, "new-task"));
      }
      if (change === "unmount") view.unmount();
      reply(Response.json({ detail: "Old control error" }, { status: 409 }));
    });
    expect(screen.queryByRole("alert")).toBeNull();
  });
}
