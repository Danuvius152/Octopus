/**
 * The sub-agent card (native-subagents.md §5).
 *
 * Both CLIs fan work out to short-lived helpers and narrate it while it runs.
 * Without this card the only trace is a tool call that sits there for minutes
 * looking stuck, then a result that appears from nowhere.
 */

import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";

import { NativeSubagentCard } from "./SubagentCard";
import { useSessionStore, type Message, type SubagentRun } from "../stores/sessionStore";

const entry: Message = { role: "system", type: "native_subagent", tool_input: { task_id: "t1", tool_call_id: "call-1" } };

const run = (o: Partial<SubagentRun> = {}): SubagentRun =>
  ({
    task_id: "t1",
    tool_use_id: "item_0",
    tool_call_id: "call-1",
    status: "running",
    name: "Explore",
    description: "searching the repo",
    prompt: "find the token",
    summary: "",
    steps: [],
    tokens: null,
    tool_uses: null,
    duration_ms: null,
    ...o,
  }) as SubagentRun;

beforeEach(() => {
  useSessionStore.setState({ subagents: {} });
});

afterEach(cleanup);

describe("SubagentCard", () => {
  it("renders nothing when there's no run for the tool call", () => {
    const { container } = render(
      <NativeSubagentCard sessionId="s1" row={entry} />
    );
    expect(container.firstChild).toBeNull();
  });

  it("says who is working and what they're doing", () => {
    useSessionStore.getState().setSubagents("s1", [
      run({ tokens: 11843, tool_uses: 3, duration_ms: 6100 }),
    ]);
    const { container } = render(
      <NativeSubagentCard sessionId="s1" row={entry} />
    );
    expect(container.querySelector(".subagent-name")?.textContent).toBe("Explore");
    expect(container.querySelector(".subagent-description")?.textContent).toBe(
      "searching the repo"
    );
    expect(container.querySelector(".subagent-meta")).toBeNull();
    fireEvent.click(screen.getByRole("button"));
    expect(container.querySelector(".subagent-meta")?.textContent).toContain(
      "3 tools"
    );
    expect(container.querySelector(".subagent-meta")?.textContent).toContain(
      "11.8k tokens"
    );
    expect(container.querySelector(".subagent-spinner")).toBeTruthy();
  });

  it.each(["Task", "Agent"])("preserves the Claude %s summary, parent status and answer layout", (tool_name) => {
    useSessionStore.getState().setSubagents("s1", [run({
      status: "completed", steps: ["Read notes"], tool_uses: 1, duration_ms: 25, tokens: 31, summary: "Token found",
    })]);
    const { container } = render(<NativeSubagentCard sessionId="s1" row={entry}
      parent={{ type: "tool_use", role: "assistant", tool_name, tool_input: { description: "Find token" } }} />);
    const toggle = screen.getByRole("button");
    expect(toggle.textContent).toMatch(/Explore.*Find token.*Completed/);
    expect(screen.queryByText(/Parent call:/)).toBeNull();
    expect(screen.getByText("Token found").closest("p")).toHaveClass("line-clamp-2");
    fireEvent.click(toggle);
    expect(screen.getByText("Parent call: started · Child work: completed")).toBeVisible();
    expect(container.querySelector(".subagent-detail")?.textContent).toMatch(/Answer.*Token found.*Read notes.*1 tool.*31 tokens.*25ms.*brief.*find the token/);
  });

  it("keeps the task, status and known zero usage ahead of the Codex output", () => {
    useSessionStore.getState().setSubagents("s1", [run({
      status: "completed", tool_uses: 0, duration_ms: 0, tokens: 0, summary: "Observed",
    })]);
    render(<NativeSubagentCard sessionId="s1" row={entry}
      parent={{ type: "tool_use", role: "assistant", tool_name: "subagent:spawn_agent" }} />);
    const toggle = screen.getByRole("button");
    expect(toggle.textContent).toMatch(/Explore.*find the token.*Completed · No confirmed answer yet/);
    expect(screen.queryByText(/Parent call:/)).toBeNull();
    fireEvent.click(toggle);
    expect(screen.getByText(/0 tools.*0 tokens.*0ms/)).toBeVisible();
    expect(screen.getByText("Observed output")).toBeVisible();
    expect(screen.getByText("Original task")).toBeVisible();
  });

  it("shows the answer when it lands, with the brief behind it", () => {
    useSessionStore
      .getState()
      .setSubagents("s1", [
        run({ status: "completed", summary: "It's in notes.txt" }),
      ]);
    const { container } = render(
      <NativeSubagentCard sessionId="s1" row={entry} />
    );
    expect(container.querySelector(".subagent-completed")).toBeTruthy();
    expect(container.querySelector(".subagent-spinner")).toBeNull();
    expect(screen.getByText("It's in notes.txt")).toBeTruthy();

    // The brief it was given is one click away, not on screen by default.
    expect(screen.queryByText("find the token")).toBeNull();
    fireEvent.click(container.querySelector(".subagent-summary-row")!);
    expect(screen.getByText("find the token")).toBeTruthy();
  });

  it("opens to show what it has been doing, step by step", () => {
    // A spinner and a token count can't answer "what is it doing?" for a run
    // that makes eighty tool calls (native-subagents.md §5).
    useSessionStore.getState().setSubagents("s1", [
      run({
        steps: ["Searching the web", "Fetching bestbuy.com", "Reading the spec"],
        tool_uses: 3,
      }),
    ]);
    const { container } = render(
      <NativeSubagentCard sessionId="s1" row={entry} />
    );
    expect(container.querySelector(".subagent-steps")).toBeNull();

    fireEvent.click(container.querySelector(".subagent-summary-row")!);
    const steps = container.querySelectorAll(".subagent-step");
    expect([...steps].map((s) => s.textContent)).toEqual([
      "Searching the web",
      "Fetching bestbuy.com",
      "Reading the spec",
    ]);
  });

  it.each([true, false])("shows a failure on both layouts (Codex=%s)", codex => {
    useSessionStore.getState().setSubagents("s1", [run({ status: "failed" })]);
    const { container } = render(
      <NativeSubagentCard sessionId="s1" row={entry}
        parent={codex ? { type: "tool_use", role: "assistant", tool_name: "subagent:spawn_agent" } : undefined} />
    );
    expect(container.querySelector(".subagent-failed")).toBeTruthy();
    expect(container.querySelector(".subagent-description")).toHaveTextContent(codex ? "find the token" : "searching the repo");
    expect(container.querySelector(".subagent-status")).toHaveTextContent("Failed");
  });

  it("keeps unfinished evidence readable and identifies a user interruption", () => {
    useSessionStore.getState().setSubagents("s1", [run({
      status: "interrupted", stop_reason: "user_stop", summary: "Partial evidence",
      steps: ["Opened the file", "Compared the references"],
    })]);
    const { container } = render(<NativeSubagentCard sessionId="s1" row={entry} />);
    expect(screen.getByText("Interrupted")).toBeTruthy();
    expect(screen.getByText("Stopped by you")).toBeTruthy();
    expect(screen.getByText("Partial evidence")).toBeTruthy();
    expect(container.querySelector(".subagent-spinner")).toBeNull();
    expect(container.querySelector(".text-success")).toBeNull();
    fireEvent.click(screen.getByRole("button"));
    expect(screen.getByText("Compared the references")).toBeTruthy();
  });

  it.each([
    ["interrupted", "parent_done", "interrupted", "Parent turn ended before completion"],
    ["interrupted", "parent_error", "interrupted", "Parent execution failed before completion"],
    ["interrupted", "parent_timeout", "interrupted", "Parent execution timed out"],
    ["interrupted", "service_shutdown", "interrupted", "Service shut down"],
    ["cancelled", null, "cancelled", null],
    ["unknown", null, "unconfirmed", null],
  ] as const)("shows %s accurately for %s", (status, stop_reason, label, explanation) => {
    useSessionStore.getState().setSubagents("s1", [run({ status, stop_reason })]);
    const { container } = render(<NativeSubagentCard sessionId="s1" row={entry} />);
    expect(screen.getByText(label[0].toUpperCase() + label.slice(1))).toBeTruthy();
    if (explanation) expect(screen.getByText(explanation)).toBeTruthy();
    expect(container.querySelector(".subagent-spinner")).toBeNull();
    expect(container.querySelector(".text-success")).toBeNull();
  });
});

describe("the store's sub-agent state", () => {
  it("builds the step trail from progress, without repeating a step", () => {
    // The wire carries the step a run is *on*; repeating the whole history
    // every second with three busy sub-agents would be silly.
    const { upsertSubagent } = useSessionStore.getState();
    upsertSubagent("s1", run({ description: "Searching the web" }));
    upsertSubagent("s1", run({ description: "Searching the web" }));
    upsertSubagent("s1", run({ description: "Fetching a page" }));

    expect(useSessionStore.getState().subagents["s1"]["call-1"].steps).toEqual([
      "Searching the web",
      "Fetching a page",
    ]);
  });

  it("takes the server's trail when a snapshot brings one", () => {
    // A reload mid-run restores history rather than starting from the line
    // it happens to be on.
    useSessionStore
      .getState()
      .setSubagents("s1", [run({ steps: ["one", "two", "three"] })]);
    useSessionStore
      .getState()
      .upsertSubagent("s1", run({ description: "four", steps: [] }));
    expect(useSessionStore.getState().subagents["s1"]["call-1"].steps).toEqual([
      "one",
      "two",
      "three",
      "four",
    ]);
  });

  it("merges partial updates instead of blanking what they omit", () => {
    // A status patch carries no name; a summary carries no counters. Each
    // observation is partial by design (native-subagents.md §3).
    const { upsertSubagent } = useSessionStore.getState();
    upsertSubagent("s1", run({ tokens: 500 }));
    upsertSubagent(
      "s1",
      run({ name: "", description: "", prompt: "", status: "completed", summary: "done" })
    );

    const stored = useSessionStore.getState().subagents["s1"]["call-1"];
    expect(stored.status).toBe("completed");
    expect(stored.summary).toBe("done");
    expect(stored.name).toBe("Explore");
    expect(stored.tokens).toBe(500);
  });

  it("keeps repeated provider tool IDs in distinct canonical calls", () => {
    const { upsertSubagent } = useSessionStore.getState();
    upsertSubagent("s1", run({ tool_call_id: "call-old", status: "completed", summary: "Old answer" }));
    upsertSubagent("s1", run({ tool_call_id: "call-new", task_id: "t2", description: "New work" }));
    expect(Object.keys(useSessionStore.getState().subagents["s1"])).toEqual(["call-old", "call-new"]);
    expect(useSessionStore.getState().subagents["s1"]["call-old"].summary).toBe("Old answer");
    expect(useSessionStore.getState().subagents["s1"]["call-new"].description).toBe("New work");
  });
});
