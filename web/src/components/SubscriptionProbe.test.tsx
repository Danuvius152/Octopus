import { Profiler, act } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render } from "@testing-library/react";
import { useSessionStore, type SessionInfo } from "../stores/sessionStore";
import { CommandNotices } from "./CommandNotices";
import { AgentDelegationEventCard } from "./AgentDelegationEventCard";

const baseSession = (id: string, status: SessionInfo["status"] = "idle"): SessionInfo => ({
  id,
  name: id,
  working_dir: "/tmp",
  status,
  created_at: "2026-12-21T00:00:00Z",
  message_count: 0,
  configuration_version: 0,
  transcript_integrity: "ok",
  archived: false,
  origin: "user",
  backend: "codex",
  can_fork: true,
  can_steer: false,
  can_observe_context: false,
  can_compact: false,
  fork_is_full_copy: false,
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  useSessionStore.setState(useSessionStore.getInitialState(), true);
});

it("does not re-render CommandNotices or AgentDelegationEventCard on unrelated session updates", () => {
  useSessionStore.setState({
    token: "probe-token",
    connected: true,
    sessions: [baseSession("child"), baseSession("unrelated", "idle")],
    archivedSessions: [],
    controlCommands: {
      "cmd-child": { id: "cmd-child", sessionId: "child", operation: "interrupt", state: "pending" },
      "cmd-other": { id: "cmd-other", sessionId: "unrelated", operation: "interrupt", state: "pending" },
    },
  });

  let commandRenders = 0;
  let delegationRenders = 0;
  render(
    <>
      <Profiler id="commands" onRender={() => { commandRenders++; }}>
        <CommandNotices sessionId="child" />
      </Profiler>
      <Profiler id="delegation" onRender={() => { delegationRenders++; }}>
        <AgentDelegationEventCard event={{
          kind: "reply",
          agentName: "Vera",
          delegationId: "child",
          body: "Review",
        }} />
      </Profiler>
    </>,
  );

  const initialCommands = commandRenders;
  const initialDelegation = delegationRenders;

  for (let i = 0; i < 20; i++) {
    act(() => {
      const state = useSessionStore.getState();
      state.updateSessionStatus("unrelated", i % 2 === 0 ? "running" : "idle");
      state.setControlCommand({
        id: "cmd-other",
        sessionId: "unrelated",
        operation: "interrupt",
        state: i % 2 === 0 ? "failed" : "pending",
        message: `tick-${i}`,
      });
    });
  }

  expect(commandRenders - initialCommands).toBe(0);
  expect(delegationRenders - initialDelegation).toBe(0);
});
