import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { AgentFormPage } from "./AgentFormPage";
import { HarnessPage } from "./HarnessPage";
import { useSessionStore, type Agent } from "../stores/sessionStore";
import { backendCatalogFixture } from "../test-support/backendCatalog";
import { deferred } from "../test-support/deferred";

function makeAgent(override: Partial<Agent> = {}): Agent {
  return {
    id: "ag1",
    name: "Octo",
    description: "Original role",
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
    ...override,
  };
}

function stalledBodyResponse(status = 200): { response: Response; resolve: (text: string) => void } {
  let controller!: ReadableStreamDefaultController<Uint8Array>;
  const response = new Response(
    new ReadableStream<Uint8Array>({
      start(c) {
        controller = c;
      },
    }),
    { status, headers: { "Content-Type": "application/json" } },
  );
  return {
    response,
    resolve(text: string) {
      controller.enqueue(new TextEncoder().encode(text));
      controller.close();
    },
  };
}

beforeEach(() => {
  vi.useFakeTimers();
  useSessionStore.setState(useSessionStore.getInitialState(), true);
  useSessionStore.setState({
    token: "deadline-token",
    accountGeneration: useSessionStore.getState().accountGeneration + 1,
    dispatchGeneration: "service-a",
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("AgentFormPage 30s request deadlines", () => {
  it.each(["headers", "body"] as const)("bounds Agent save when %s stalls, retains draft, and allows read-only check without resending", async (phase) => {
    const existing = makeAgent();
    const stalled = stalledBodyResponse(200);
    let writes = 0;
    let reads = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
        const target = String(url);
        if (target.endsWith("/api/backends")) return Response.json(backendCatalogFixture(["claude-code"]));
        if (target.endsWith("/connectors")) return Response.json({ installation_ids: [] });
        if (init?.method === "PATCH") {
          writes++;
          return phase === "headers" ? new Promise<Response>(() => {}) : stalled.response;
        }
        if (target.includes("/api/agents")) {
          reads++;
          return Response.json([existing]);
        }
        return Response.json([]);
      }),
    );

    useSessionStore.setState({ agents: [existing], archivedAgents: [] });
    useSessionStore.getState().openAgentForm(existing.id);
    await act(async () => {
      render(<AgentFormPage onToggleSidebar={() => {}} />);
    });

    fireEvent.change(screen.getByLabelText("One-line role"), { target: { value: "Edited draft role" } });
    fireEvent.click(screen.getByRole("button", { name: "Save Agent" }));
    expect(screen.getByRole("button", { name: "Save Agent" })).toBeDisabled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });

    expect(screen.getByRole("alert")).toHaveTextContent("Save result unknown");
    expect(screen.getByLabelText("One-line role")).toHaveValue("Edited draft role");
    expect(screen.getByRole("button", { name: "Save Agent" })).toBeEnabled();
    expect(writes).toBe(1);

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Check saved values" }));
    });
    expect(reads).toBe(1);
    expect(writes).toBe(1);
    if (phase === "body") {
      await act(async () => {
        stalled.resolve(JSON.stringify({ ...existing, description: "Late response" }));
      });
    }
    expect(screen.getByLabelText("One-line role")).toHaveValue("Edited draft role");
    expect(writes).toBe(1);
  });

  it.each(["headers", "body"] as const)("bounds Agent manual Check saved values when %s stalls", async (phase) => {
    const existing = makeAgent();
    const stalledRead = stalledBodyResponse(200);
    let writes = 0;
    let reads = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
        const target = String(url);
        if (target.endsWith("/api/backends")) return Response.json(backendCatalogFixture(["claude-code"]));
        if (target.endsWith("/connectors")) return Response.json({ installation_ids: [] });
        if (init?.method === "PATCH") {
          writes++;
          return Response.json({}, { status: 503 });
        }
        if (target.includes("/api/agents")) {
          reads++;
          return phase === "headers" ? new Promise<Response>(() => {}) : stalledRead.response;
        }
        return Response.json([]);
      }),
    );

    useSessionStore.setState({ agents: [existing], archivedAgents: [] });
    useSessionStore.getState().openAgentForm(existing.id);
    await act(async () => {
      render(<AgentFormPage onToggleSidebar={() => {}} />);
    });

    fireEvent.change(screen.getByLabelText("One-line role"), { target: { value: "Keep me" } });
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Save Agent" }));
    });
    expect(screen.getByRole("button", { name: "Check saved values" })).toBeEnabled();

    fireEvent.click(screen.getByRole("button", { name: "Check saved values" }));
    expect(screen.getByRole("button", { name: "Checking…" })).toBeDisabled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });

    expect(screen.getByText(/Could not read saved values/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Check saved values" })).toBeEnabled();
    expect(screen.getByLabelText("One-line role")).toHaveValue("Keep me");
    expect(reads).toBe(1);
    expect(writes).toBe(1);
  });

  it.each(["headers", "body"] as const)("bounds Agent archive when %s stalls and releases button before follow-up refresh stalls", async (phase) => {
    const existing = makeAgent();
    const stalled = stalledBodyResponse(200);
    const stalledRefresh = deferred<Response>();
    let archives = 0;
    vi.spyOn(window, "confirm").mockReturnValue(true);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
        const target = String(url);
        if (target.endsWith("/api/backends")) return Response.json(backendCatalogFixture(["claude-code"]));
        if (target.endsWith("/connectors")) return Response.json({ installation_ids: [] });
        if (target.endsWith("/archive") && init?.method === "POST") {
          archives++;
          return phase === "headers" ? new Promise<Response>(() => {}) : stalled.response;
        }
        if (target.includes("/api/agents")) return stalledRefresh.promise;
        return Response.json([]);
      }),
    );

    useSessionStore.setState({ agents: [existing], archivedAgents: [] });
    useSessionStore.getState().openAgentForm(existing.id);
    await act(async () => {
      render(<AgentFormPage onToggleSidebar={() => {}} />);
    });

    fireEvent.change(screen.getByLabelText("One-line role"), { target: { value: "Unsaved edit" } });
    fireEvent.click(screen.getByRole("button", { name: "Archive agent" }));
    expect(screen.getByRole("button", { name: "Archive agent" })).toBeDisabled();
    expect(screen.getByLabelText("One-line role")).toBeEnabled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });

    expect(screen.getByText(/Archive result unknown/)).toBeVisible();
    expect(screen.getByRole("button", { name: "Archive agent" })).toBeEnabled();
    expect(screen.getByLabelText("One-line role")).toHaveValue("Unsaved edit");
    expect(archives).toBe(1);
  });

  it.each(["headers", "body"] as const)("bounds Agent restore when %s stalls without auto-resending", async (phase) => {
    const retired = makeAgent({ id: "ag-archived", name: "Retired", archived: true });
    const other = makeAgent({ id: "ag-other", name: "Other", archived: true });
    const stalled = stalledBodyResponse(200);
    const stalledRefresh = deferred<Response>();
    let restores = 0;
    let initialLoad = true;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
        const target = String(url);
        if (target.endsWith("/api/backends")) return Response.json(backendCatalogFixture(["claude-code"]));
        if (target.endsWith("/unarchive") && init?.method === "POST") {
          restores++;
          return phase === "headers" ? new Promise<Response>(() => {}) : stalled.response;
        }
        if (target.includes("include_archived=true")) {
          if (initialLoad) {
            initialLoad = false;
            return Response.json([retired, other]);
          }
          return stalledRefresh.promise;
        }
        return Response.json([]);
      }),
    );

    useSessionStore.setState({
      agents: [],
      archivedAgents: [retired, other],
      mainView: "agent-form",
      pageTab: "all",
    });
    await act(async () => {
      render(<AgentFormPage onToggleSidebar={() => {}} />);
    });

    const restoreButtons = screen.getAllByRole("button", { name: "Restore" });
    fireEvent.click(restoreButtons[0]);
    expect(restoreButtons[0]).toBeDisabled();
    expect(restoreButtons[1]).toBeEnabled();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });

    expect(screen.getByText(/Restore result unknown/)).toBeVisible();
    expect(restoreButtons[0]).toBeEnabled();
    expect(restores).toBe(1);
  });
});

describe("HarnessPage model login 30s request deadlines", () => {
  it.each(["headers", "body"] as const)("bounds Claude start when %s stalls and exposes read-only refresh", async (phase) => {
    const stalled = stalledBodyResponse(201);
    let starts = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: RequestInfo | URL) => {
        const target = String(url);
        if (target.endsWith("/oauth/start")) {
          starts++;
          return phase === "headers" ? new Promise<Response>(() => {}) : stalled.response;
        }
        return Response.json([]);
      }),
    );

    await act(async () => {
      render(<HarnessPage onToggleSidebar={() => {}} />);
    });
    fireEvent.click(screen.getByText("Sign in to Claude Code or Codex"));
    fireEvent.click(screen.getByRole("button", { name: /Claude Code.*Sign in with Anthropic/ }));

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });

    expect(screen.getByText(/timed out after 30 seconds/i)).toBeVisible();
    expect(screen.getByRole("button", { name: "Refresh credential list" })).toBeVisible();
    expect(starts).toBe(1);
  });

  it.each(["headers", "body"] as const)("bounds Claude complete when %s stalls, retains draft, and offers read-only refresh", async (phase) => {
    const stalled = stalledBodyResponse(201);
    let completes = 0;
    let listReads = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: RequestInfo | URL) => {
        const target = String(url);
        if (target.endsWith("/oauth/start")) {
          return Response.json({ login_id: "login-1", device_url: "https://claude.ai/oauth/authorize" });
        }
        if (target.endsWith("/oauth/complete")) {
          completes++;
          return phase === "headers" ? new Promise<Response>(() => {}) : stalled.response;
        }
        if (target.endsWith("/api/credentials")) listReads++;
        return Response.json([]);
      }),
    );

    await act(async () => {
      render(<HarnessPage onToggleSidebar={() => {}} />);
    });
    fireEvent.click(screen.getByText("Sign in to Claude Code or Codex"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Claude Code.*Sign in with Anthropic/ }));
    });
    fireEvent.change(screen.getByLabelText("Label"), { target: { value: "My Claude" } });
    fireEvent.change(screen.getByLabelText("Code from browser"), { target: { value: "secret-code" } });
    fireEvent.click(screen.getByRole("button", { name: "Finish sign-in" }));

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });

    expect(screen.getByText(/timed out after 30 seconds/i)).toBeVisible();
    expect(screen.getByRole("button", { name: "Wait again" })).toBeVisible();
    expect(screen.getByRole("button", { name: "Cancel sign-in" })).toBeEnabled();
    expect(completes).toBe(1);
    const readsBefore = listReads;
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Refresh credential list" }));
    });
    expect(listReads).toBe(readsBefore + 1);
    expect(completes).toBe(1);
  });

  it.each(["headers", "body"] as const)("bounds Claude cancel when %s stalls without resending", async (phase) => {
    const stalled = stalledBodyResponse(200);
    let cancels = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: RequestInfo | URL) => {
        const target = String(url);
        if (target.endsWith("/oauth/start")) {
          return Response.json({ login_id: "login-1", device_url: "https://claude.ai/oauth/authorize" });
        }
        if (target.endsWith("/oauth/cancel")) {
          cancels++;
          return phase === "headers" ? new Promise<Response>(() => {}) : stalled.response;
        }
        return Response.json([]);
      }),
    );

    await act(async () => {
      render(<HarnessPage onToggleSidebar={() => {}} />);
    });
    fireEvent.click(screen.getByText("Sign in to Claude Code or Codex"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: /Claude Code.*Sign in with Anthropic/ }));
    });
    fireEvent.click(screen.getByRole("button", { name: "Cancel sign-in" }));

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });

    expect(screen.getByText(/timed out after 30 seconds/i)).toBeVisible();
    expect(screen.getByRole("button", { name: "Cancel sign-in" })).toBeEnabled();
    expect(cancels).toBe(1);
  });

  it.each(["headers", "body"] as const)("bounds Codex start when %s stalls and retains label draft", async (phase) => {
    const stalled = stalledBodyResponse(201);
    let starts = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: RequestInfo | URL) => {
        const target = String(url);
        if (target.endsWith("/codex/start")) {
          starts++;
          return phase === "headers" ? new Promise<Response>(() => {}) : stalled.response;
        }
        return Response.json([]);
      }),
    );

    await act(async () => {
      render(<HarnessPage onToggleSidebar={() => {}} />);
    });
    fireEvent.click(screen.getByText("Sign in to Claude Code or Codex"));
    fireEvent.click(screen.getByRole("button", { name: /Codex.*Sign in with ChatGPT/ }));
    fireEvent.change(screen.getByLabelText("Label"), { target: { value: "Work Codex" } });
    fireEvent.click(screen.getByRole("button", { name: "Continue" }));

    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });

    expect(screen.getByText(/timed out after 30 seconds/i)).toBeVisible();
    expect(screen.getByRole("button", { name: "Refresh credential list" })).toBeVisible();
    expect(starts).toBe(1);

    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    fireEvent.click(screen.getByRole("button", { name: /Codex.*Sign in with ChatGPT/ }));
    expect(screen.getByLabelText("Label")).toHaveValue("Work Codex");
  });
});

describe("AgentFormPage connector reservation interruption", () => {
  it.each(["save", "tab"] as const)(
    "settles an unused connector reservation and drops stale intentId when interrupted by %s",
    async (interruption) => {
      const existing = makeAgent();
      const reservation = deferred<Response>();
      const saveReply = deferred<Response>();
      const reservedIntents: string[] = [];
      const settledOps: string[] = [];
      let patches = 0;

      vi.stubGlobal(
        "fetch",
        vi.fn(async (url: RequestInfo | URL, init?: RequestInit) => {
          const target = String(url);
          if (target.endsWith("/api/backends")) return Response.json(backendCatalogFixture(["claude-code"]));
          if (target.endsWith("/connectors")) return Response.json({ installation_ids: [] });
          if (target.endsWith("/operations") && init?.method === "POST") {
            const body = JSON.parse(String(init.body)) as { intent_id: string };
            reservedIntents.push(body.intent_id);
            if (reservedIntents.length === 1) return reservation.promise;
            return Response.json({ operation_id: "op-second", reserved: true });
          }
          if (target.endsWith("/settle") && init?.method === "POST") {
            const match = target.match(/\/operations\/([^/]+)\/settle$/);
            settledOps.push(match?.[1] ?? "");
            return Response.json({ disposition: "not_sent", enabled: false });
          }
          if (init?.method === "PATCH") {
            patches++;
            if (target.includes("/connectors/")) return new Response(null, { status: 204 });
            return saveReply.promise;
          }
          if (target.includes("/api/agents")) return Response.json([existing]);
          return Response.json([]);
        }),
      );

      useSessionStore.setState({
        agents: [existing],
        archivedAgents: [],
        connectorInstallations: [{
          id: "conn-1",
          label: "GitHub Main",
          kind: "github",
          auth_type: "oauth",
          scopes: [],
          external_account_id: "1",
          enable_by_default: false,
          needs_reconnect: false,
          token_expires_at: null,
          last_refresh_error_code: null,
          created_at: "2026-11-14",
        }],
      });
      useSessionStore.getState().openAgentForm(existing.id);
      await act(async () => {
        render(<AgentFormPage onToggleSidebar={() => {}} />);
      });

      const checkbox = screen.getByRole("checkbox", { name: /GitHub Main/ });
      fireEvent.click(checkbox);
      expect(reservedIntents).toHaveLength(1);

      if (interruption === "save") {
        fireEvent.click(screen.getByRole("button", { name: "Save Agent" }));
      } else {
        fireEvent.click(screen.getByRole("button", { name: /^All\b/ }));
      }

      await act(async () => {
        reservation.resolve(Response.json({ operation_id: "op-first", reserved: true }));
      });
      expect(settledOps).toEqual(["op-first"]);
      expect(patches).toBe(interruption === "save" ? 1 : 0);

      if (interruption === "save") {
        await act(async () => {
          saveReply.resolve(Response.json({ detail: "Conflict" }, { status: 409 }));
        });
      } else {
        await act(async () => {
          fireEvent.click(screen.getAllByRole("button", { name: "Edit" })[0]!);
        });
      }

      const nextCheckbox = screen.getByRole("checkbox", { name: /GitHub Main/ });
      await act(async () => {
        fireEvent.click(nextCheckbox);
      });
      expect(reservedIntents).toHaveLength(2);
      expect(reservedIntents[1]).not.toBe(reservedIntents[0]);
    },
  );
});
