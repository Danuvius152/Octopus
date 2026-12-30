import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import {
  deleteCustomConnector,
  deleteInstallation,
  fetchAgentConnectors,
  getOAuthClient,
  pollConnectorOAuth,
  reserveAgentConnector,
  setOAuthClient,
  settleAgentConnector,
  updateInstallation,
} from "./connectors";
import {
  applicationUrl,
  archiveApplication,
  buildApplication,
  deleteApplication,
  fetchApplication,
  setApplicationPinned,
  unarchiveApplication,
  updateApplication,
} from "./applications";
import { setAgentPinned } from "./agents";
import { postArchive } from "../lib/sessionArchive";
import { RequestDeadline } from "../lib/requestDeadline";
import { useSessionFork } from "../hooks/useSessionFork";
import { AgentFormPage } from "../components/AgentFormPage";
import { HarnessPage } from "../components/HarnessPage";
import { TranscriptIntegrityNotice } from "../components/TranscriptIntegrityNotice";
import { backendCatalogFixture } from "../test-support/backendCatalog";
import { useSessionStore, type Agent } from "../stores/sessionStore";

const rawId = "a/b?c=1#d foo%20bar";
const encodedOnce = "a%2Fb%3Fc%3D1%23d%20foo%2520bar";
const doubleEncoded = encodeURIComponent(encodedOnce);

let requestedUrls: string[];

beforeEach(() => {
  requestedUrls = [];
  useSessionStore.setState({
    ...useSessionStore.getInitialState(),
    token: "tok",
    accountGeneration: useSessionStore.getState().accountGeneration + 1,
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      requestedUrls.push(url);
      if (url.includes("/connectors") && url.endsWith("/connectors")) {
        return Response.json({ installation_ids: [] });
      }
      if (url.includes("/operations/") && url.endsWith("/settle")) {
        return Response.json({ disposition: "applied", enabled: true });
      }
      if (url.endsWith("/operations")) {
        return Response.json({ operation_id: "op", reserved: false });
      }
      if (url.endsWith("/build")) {
        return Response.json({
          id: rawId, name: "App", description: "", app_dir: "/apps/example", entrypoint: "index.html",
          status: "building", writer_exit_unconfirmed: false, latest_build: { state: "building" },
          archived: false, pinned: true, created_at: "2026-12-21T00:00:00Z", updated_at: "2026-12-21T00:00:00Z",
        });
      }
      return Response.json({ id: rawId, updated_at: "2026-12-21T00:00:00Z" });
    }),
  );
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function expectSingleEncoded(url: string, expectedPath: string) {
  expect(url).toContain(expectedPath);
  expect(url).not.toContain(doubleEncoded);
}

describe("dynamic path segment single encoding", () => {
  it("encodes connector single path segments once without double encoding", async () => {
    const controller = new AbortController();
    await pollConnectorOAuth("tok", rawId);
    await updateInstallation("tok", rawId, { label: "renamed" });
    await deleteInstallation("tok", rawId);
    await getOAuthClient("tok", rawId);
    await setOAuthClient("tok", rawId, "cid", "csec");
    await deleteCustomConnector("tok", rawId);
    await fetchAgentConnectors("tok", rawId, controller.signal);
    await reserveAgentConnector("tok", rawId, rawId, { enabled: true, intent_id: "intent" });
    await settleAgentConnector("tok", rawId, rawId, rawId);

    expectSingleEncoded(requestedUrls[0], `/api/connectors/oauth/status/${encodedOnce}`);
    expectSingleEncoded(requestedUrls[1], `/api/connectors/${encodedOnce}`);
    expectSingleEncoded(requestedUrls[2], `/api/connectors/${encodedOnce}`);
    expectSingleEncoded(requestedUrls[3], `/api/connectors/${encodedOnce}/oauth-client`);
    expectSingleEncoded(requestedUrls[4], `/api/connectors/${encodedOnce}/oauth-client`);
    expectSingleEncoded(requestedUrls[5], `/api/connectors/custom/${encodedOnce}`);
    expectSingleEncoded(requestedUrls[6], `/api/agents/${encodedOnce}/connectors`);
    expectSingleEncoded(requestedUrls[7], `/api/agents/${encodedOnce}/connectors/${encodedOnce}/operations`);
    expectSingleEncoded(requestedUrls[8], `/api/agents/${encodedOnce}/connectors/${encodedOnce}/operations/${encodedOnce}/settle`);
  });

  it("encodes application API and iframe URL path segments once", async () => {
    const controller = new AbortController();
    await archiveApplication("tok", rawId);
    await deleteApplication("tok", rawId, false);
    await unarchiveApplication("tok", rawId);
    await setApplicationPinned("tok", rawId, true);
    await setApplicationPinned("tok", rawId, false);
    await fetchApplication("tok", rawId, controller.signal);
    await updateApplication("tok", rawId, { name: "new" });
    await buildApplication("tok", rawId, "hi");

    expectSingleEncoded(requestedUrls[0], `/api/applications/${encodedOnce}/archive`);
    expectSingleEncoded(requestedUrls[1], `/api/applications/${encodedOnce}?keep_files=false`);
    expectSingleEncoded(requestedUrls[2], `/api/applications/${encodedOnce}/unarchive`);
    expectSingleEncoded(requestedUrls[3], `/api/applications/${encodedOnce}/pin`);
    expectSingleEncoded(requestedUrls[4], `/api/applications/${encodedOnce}/unpin`);
    expectSingleEncoded(requestedUrls[5], `/api/applications/${encodedOnce}`);
    expectSingleEncoded(requestedUrls[6], `/api/applications/${encodedOnce}`);
    expectSingleEncoded(requestedUrls[7], `/api/applications/${encodedOnce}/build`);
    expectSingleEncoded(applicationUrl(rawId, "v1%202"), `/apps/${encodedOnce}/?v=v1%25202`);
  });

  it("encodes agent pin and session archive path segments once", async () => {
    await setAgentPinned("tok", rawId, true).catch(() => {});
    const deadline = new RequestDeadline();
    await postArchive(rawId, "tok", false, deadline);

    expectSingleEncoded(requestedUrls[0], `/api/agents/${encodedOnce}/pin`);
    expectSingleEncoded(requestedUrls[1], `/api/sessions/${encodedOnce}/archive?replace=false`);
  });

  it("encodes Codex login status path segment once", async () => {
    vi.useFakeTimers();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        requestedUrls.push(url);
        if (url.endsWith("/codex/start")) return Response.json({ login_id: rawId });
        if (url.includes("/codex/") && url.endsWith("/status")) return Response.json({ state: "pending" });
        return Response.json([]);
      }),
    );
    await act(async () => {
      render(<HarnessPage onToggleSidebar={() => {}} />);
    });
    fireEvent.click(screen.getByText("Sign in to Claude Code or Codex"));
    fireEvent.click(screen.getByRole("button", { name: /Codex.*Sign in with ChatGPT/ }));
    fireEvent.change(screen.getByLabelText("Label"), { target: { value: "Codex" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Continue" }));
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(600);
    });
    const statusUrl = requestedUrls.find((u) => u.includes("/codex/") && u.endsWith("/status"));
    expect(statusUrl).toBeDefined();
    expectSingleEncoded(statusUrl!, `/api/credentials/codex/${encodedOnce}/status`);
  });

  it("encodes Agent form PATCH, archive, and unarchive path segments once", async () => {
    const existing: Agent = {
      id: rawId,
      name: "Octo",
      description: "Old",
      avatar: "🐙",
      system_prompt: "",
      model: null,
      credential_id: null,
      backend: "claude-code",
      mcp_servers: ["ask", "bg"],
      tool_allow: "",
      tool_deny: "",
      is_system: false,
      archived: false,
      pinned: true,
      pin_order: 1,
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
      active_session_count: 0,
      subagents: [],
    };
    const archived = { ...existing, archived: true };
    let isArchived = false;
    vi.spyOn(window, "confirm").mockReturnValue(true);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        requestedUrls.push(url);
        if (url.endsWith("/api/backends")) return Response.json(backendCatalogFixture(["claude-code"]));
        if (url.endsWith("/connectors")) return Response.json({ installation_ids: [] });
        if (init?.method === "PATCH") return Response.json({ ...existing, description: "New" });
        if (url.endsWith("/archive")) { isArchived = true; return Response.json(archived); }
        if (url.endsWith("/unarchive")) { isArchived = false; return Response.json(existing); }
        return Response.json([isArchived ? archived : existing]);
      }),
    );

    useSessionStore.setState({ agents: [existing], archivedAgents: [] });
    useSessionStore.getState().openAgentForm(existing.id);
    await act(async () => {
      render(<AgentFormPage onToggleSidebar={() => {}} />);
    });
    fireEvent.change(screen.getByLabelText("One-line role"), { target: { value: "New" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save Agent" }));
    });
    const patchUrl = requestedUrls.find((u) => u.includes(`/api/agents/${encodedOnce}`) && !u.includes("/connectors") && !u.endsWith("/archive") && !u.endsWith("/unarchive"));
    expect(patchUrl).toBeDefined();
    expectSingleEncoded(patchUrl!, `/api/agents/${encodedOnce}`);

    await act(async () => {
      useSessionStore.setState({ agents: [existing], archivedAgents: [], mainView: "agent-form", pageTab: "form" });
      useSessionStore.getState().openAgentForm(existing.id);
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Archive agent" }));
    });
    expectSingleEncoded(requestedUrls.find((u) => u.endsWith("/archive"))!, `/api/agents/${encodedOnce}/archive`);

    await act(async () => {
      useSessionStore.setState({ agents: [], archivedAgents: [archived], mainView: "agent-form", pageTab: "all" });
    });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Restore" }));
    });
    expectSingleEncoded(requestedUrls.find((u) => u.endsWith("/unarchive"))!, `/api/agents/${encodedOnce}/unarchive`);
  });

  it("encodes session transcript-export, reset, and duplicate path segments once", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        requestedUrls.push(url);
        if (url.endsWith("/transcript-export")) return new Response("ok");
        if (url.endsWith("/reset")) return Response.json({ ok: true });
        return Response.json({ id: "dup" });
      }),
    );
    const originalCreate = URL.createObjectURL;
    const originalRevoke = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:test");
    URL.revokeObjectURL = vi.fn();
    try {
      render(<TranscriptIntegrityNotice sessionId={rawId} />);
      await act(async () => {
        fireEvent.click(screen.getByRole("button"));
      });
    } finally {
      URL.createObjectURL = originalCreate;
      URL.revokeObjectURL = originalRevoke;
    }

    await act(async () => {
      useSessionStore.setState({
        activeSessionId: rawId,
        mainView: "chat",
        sessions: [
          {
            id: rawId,
            name: "Session",
            working_dir: "/tmp",
            status: "idle",
            created_at: "2026-01-01T00:00:00Z",
            archived: false,
            backend: "codex",
            message_count: 0,
            configuration_version: 0,
            transcript_integrity: "ok",
            can_steer: false,
            can_observe_context: false,
            can_compact: false,
            can_fork: false,
            fork_is_full_copy: false,
            origin: "user",
            agent_id: "ag1",
          },
        ],
        dispatchStates: {
          [rawId]: {
            generation: "svc",
            revision: 1,
            paused: false,
            active_request_id: null,
            active_operation: null,
            items: [],
          },
        },
      });
    });
    const { result } = renderHook(() => useSessionFork());
    await act(async () => {
      await result.current.reset(rawId);
    });
    await act(async () => {
      result.current.queueFork(rawId, "copy");
    });

    expectSingleEncoded(requestedUrls.find((u) => u.endsWith("/transcript-export"))!, `/api/sessions/${encodedOnce}/transcript-export`);
    expectSingleEncoded(requestedUrls.find((u) => u.endsWith("/reset"))!, `/api/sessions/${encodedOnce}/reset`);
    expectSingleEncoded(requestedUrls.find((u) => u.endsWith("/duplicate"))!, `/api/sessions/${encodedOnce}/duplicate`);
  });
});
