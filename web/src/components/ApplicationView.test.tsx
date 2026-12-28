/**
 * Renderer tests for the application main pane (applications.md §7): the
 * ready / building / failed branches, the change-request composer, reload,
 * and frame mounting.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";

import { ApplicationView } from "./ApplicationView";
import { applications as applicationList } from "../lib/applicationList";
import { useSessionStore, type Application } from "../stores/sessionStore";

function application(overrides: Partial<Application> = {}): Application {
  return {
    id: "a1",
    name: "Habit Tracker",
    writer_exit_unconfirmed: false,
    latest_build: { state: "unknown", request_id: null, error: null },
    description: "Track habits",
    icon: "✅",
    agent_id: "ag1",
    session_id: "s1",
    app_dir: "/tmp/apps/habit-tracker",
    entrypoint: "index.html",
    status: "ready",
    error: null,
    archived: false,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    last_built_at: "2026-01-01T00:00:00Z",
    pinned: true,
    pin_order: 1,
    ...overrides,
  };
}

const agent = {
  id: "ag1",
  name: "Octo",
  avatar: "🐙",
} as unknown as ReturnType<typeof useSessionStore.getState>["agents"][number];

let fetchMock: ReturnType<typeof vi.fn>;
// jsdom honours cookie path scoping, so a cookie written with `path=/apps`
// is invisible to `document.cookie` on a page served from `/` — exactly the
// scoping we want in production. Capture the writes instead.
let cookieWrites: string[];
let restoreCookie: (() => void) | null = null;

/** Open the header's Iterate popover — where the change-request composer and
 * the build-session link live now (app-agent-access.md §7). */
function openIterate() {
  fireEvent.click(document.querySelector(".btn-application-iterate")!);
}

function mount(app: Application) {
  useSessionStore.setState({
    token: "tok",
    agents: [agent],
    applications: [app],
    activeApplicationId: app.id,
    mainView: "application",
  });
  return render(<ApplicationView onToggleSidebar={() => {}} />);
}

beforeEach(() => {
  useSessionStore.setState({ token: "tok", accountGeneration: useSessionStore.getState().accountGeneration + 1 });
  fetchMock = vi.fn(
    async (_url: unknown, init?: RequestInit) =>
      new Response(JSON.stringify(init?.method === "POST" ? application() : [application()]), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      })
  );
  vi.stubGlobal("fetch", fetchMock);

  cookieWrites = [];
  const proto = Object.getPrototypeOf(document);
  const original = Object.getOwnPropertyDescriptor(proto, "cookie")!;
  Object.defineProperty(document, "cookie", {
    configurable: true,
    get: () => original.get!.call(document),
    set: (v: string) => {
      cookieWrites.push(v);
      original.set!.call(document, v);
    },
  });
  restoreCookie = () => {
    delete (document as unknown as Record<string, unknown>).cookie;
    restoreCookie = null;
  };
});

afterEach(() => {
  cleanup();
  useSessionStore.getState().setToken("");
  restoreCookie?.();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe("ApplicationView", () => {
  it("keeps a ready app closed and explains how to verify writer exit", () => {
    const { container } = mount(application({ writer_exit_unconfirmed: true }));
    expect(container.querySelector("iframe")).toBeNull();
    expect(container.textContent).toContain("serve --confirm-app-writers-exited a1");
    expect(container.querySelector<HTMLButtonElement>(".btn-application-iterate")?.disabled).toBe(true);
  });
  it("renders the app in an iframe when ready", () => {
    const { container } = mount(application());
    const frame = container.querySelector("iframe.application-frame");
    expect(frame).toBeTruthy();
    expect(frame!.getAttribute("src")).toContain("/apps/a1/");
    // Without allow-same-origin the app's localStorage throws; without
    // withholding allow-top-navigation it could navigate Octopus away.
    const sandbox = frame!.getAttribute("sandbox") || "";
    expect(sandbox).toContain("allow-same-origin");
    expect(sandbox).toContain("allow-scripts");
    expect(sandbox).not.toContain("allow-top-navigation");
  });

  it("mounts the frame without writing a login cookie", () => {
    mount(application());
    expect(cookieWrites).toEqual([]);
  });

  it("shows the builder while building, not a frame", () => {
    const { container } = mount(application({ status: "building" }));
    expect(container.querySelector("iframe")).toBeNull();
    expect(screen.getByText(/Octo is building Habit Tracker/)).toBeTruthy();
  });

  it("shows the failure reason when the build produced no page", () => {
    const { container } = mount(
      application({ status: "failed", error: "index.html was never written" })
    );
    expect(container.querySelector("iframe")).toBeNull();
    expect(screen.getByText("index.html was never written")).toBeTruthy();
  });

  it.each(["succeeded", "unknown"] as const)("does not blame a %s build for an unavailable page", (state) => {
    const { container } = mount(application({
      status: "failed",
      error: "missing.html is unavailable.",
      entrypoint: "missing.html",
      latest_build: { state, request_id: state === "unknown" ? null : "r1", error: null },
    }));
    expect(screen.getByText("missing.html is unavailable.")).toBeVisible();
    expect(container.querySelector(".app-status-label-short")).toHaveTextContent("Unavailable");
    expect(screen.queryByText(/Build failed|didn't produce a page/i)).toBeNull();
  });

  it("reload re-navigates the frame", () => {
    const { container } = mount(application());
    const before = container
      .querySelector("iframe.application-frame")!
      .getAttribute("src");
    fireEvent.click(screen.getByLabelText("Reload the app"));
    const after = container
      .querySelector("iframe.application-frame")!
      .getAttribute("src");
    expect(after).not.toEqual(before);
  });

  it("reports an unavailable new entrypoint while preserving the open frame until reload", () => {
    const { container } = mount(application());
    const frame = container.querySelector("iframe.application-frame");
    act(() => useSessionStore.setState({
      applications: [application({ status: "failed", entrypoint: "unavailable.html", error: "unavailable.html is missing." })],
    }));
    expect(container.querySelector("iframe.application-frame")).toBe(frame);
    expect(screen.getByRole("alert")).toHaveTextContent("unavailable.html is missing.");
    fireEvent.click(screen.getByLabelText("Reload the app"));
    expect(container.querySelector("iframe.application-frame")).toBeNull();
    expect(screen.getByText("unavailable.html is missing.")).toBeVisible();
  });

  it("a finished rebuild swaps the frame without a manual reload", async () => {
    const rebuilt = application({ last_built_at: "2026-02-02T00:00:00Z", session_id: null });
    fetchMock.mockImplementation(async (url: unknown, init?: RequestInit) => {
      if (String(url).endsWith("/api/applications/a1")) {
        return new Response(JSON.stringify(rebuilt), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      return new Response(JSON.stringify(init?.method === "POST" ? rebuilt : [rebuilt]), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });
    const { container } = mount(application());
    const before = container
      .querySelector("iframe.application-frame")!
      .getAttribute("src");
    act(() => applicationList.receive({ type: "application_updated", application: rebuilt }));
    // WS alone does not swap the frame before HTTP confirmation.
    expect(container.querySelector("iframe.application-frame")!.getAttribute("src")).toEqual(before);
    await waitFor(() => {
      expect(
        container.querySelector("iframe.application-frame")!.getAttribute("src")
      ).not.toEqual(before);
    });
  });

  it("a change request POSTs to the build route and clears the box", async () => {
    mount(application());
    openIterate();
    const box = screen.getByPlaceholderText(/Ask Octo for a change/);
    fireEvent.change(box, { target: { value: "add a dark mode" } });
    fireEvent.click(screen.getByLabelText("Send the change request"));

    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([u, init]) => {
          const body = (init as RequestInit | undefined)?.body;
          return (
            String(u).endsWith("/api/applications/a1/build") &&
            typeof body === "string" &&
            JSON.parse(body).prompt === "add a dark mode"
          );
        })
      ).toBe(true)
    );
    // The panel closes itself on success — the status badge in the same
    // header takes over from there.
    await waitFor(() =>
      expect(screen.queryByPlaceholderText(/Ask Octo for a change/)).toBeNull()
    );
    openIterate();
    expect(
      (screen.getByPlaceholderText(/Ask Octo for a change/) as HTMLTextAreaElement)
        .value
    ).toBe("");
  });

  it("Enter sends, Shift+Enter doesn't", async () => {
    mount(application());
    openIterate();
    const box = screen.getByPlaceholderText(/Ask Octo for a change/);

    fireEvent.change(box, { target: { value: "tweak it" } });
    fireEvent.keyDown(box, { key: "Enter", shiftKey: true });
    expect(
      fetchMock.mock.calls.some(([u]) => String(u).includes("/build"))
    ).toBe(false);

    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() =>
      expect(
        fetchMock.mock.calls.some(([u]) => String(u).includes("/build"))
      ).toBe(true)
    );
  });

  it.each([{ isComposing: true }, { keyCode: 229 }])("keeps Iterate draft during IME Enter %j", async flags => {
    mount(application());
    openIterate();
    const box = screen.getByPlaceholderText(/Ask Octo for a change/);
    fireEvent.change(box, { target: { value: "正在确认中文" } });
    const event = new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true, ...flags });
    fireEvent(box, event);
    expect(event.defaultPrevented).toBe(false);
    expect(box).toHaveValue("正在确认中文");
    expect(box).toBeVisible();
    expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/build"))).toHaveLength(0);
    fireEvent.keyDown(box, { key: "Enter" });
    await waitFor(() => expect(fetchMock.mock.calls.filter(([url]) => String(url).endsWith("/build"))).toHaveLength(1));
  });

  it("surfaces a build-request failure", async () => {
    fetchMock.mockImplementation(
      async () =>
        new Response(JSON.stringify({ detail: "agent is gone" }), {
          status: 409,
          headers: { "Content-Type": "application/json" },
        })
    );
    mount(application());
    openIterate();
    fireEvent.change(screen.getByPlaceholderText(/Ask Octo for a change/), {
      target: { value: "fix it" },
    });
    fireEvent.click(screen.getByLabelText("Send the change request"));
    await waitFor(() => expect(screen.getByText("agent is gone")).toBeTruthy());
  });

  it("removes the open build link and previous warning after confirming an unbind", async () => {
    const unbound = application({ session_id: null });
    fetchMock.mockImplementation(async () => Response.json(unbound));
    mount(application({ latest_build: { state: "failed", request_id: "old", error: "Old failure" } }));
    openIterate();
    expect(screen.getByTitle("Open the build session with Octo")).toBeVisible();
    act(() => applicationList.receive({ type: "application_updated", application: unbound }));
    expect(screen.getByTitle("Open the build session with Octo")).toBeVisible();
    await waitFor(() => expect(screen.queryByTitle("Open the build session with Octo")).toBeNull());
    expect(screen.queryByText("Old failure")).toBeNull();
    expect(useSessionStore.getState().applications[0].latest_build.state).toBe("unknown");
  });

  it("opening the build session switches the pane back to chat", async () => {
    mount(application());
    openIterate();
    fireEvent.click(screen.getByTitle("Open the build session with Octo"));
    await waitFor(() =>
      expect(useSessionStore.getState().activeSessionId).toBe("s1")
    );
    expect(useSessionStore.getState().mainView).toBe("chat");
  });

  it("opening the build session adds it to the sidebar list", async () => {
    // The build session was created server-side, so the sidebar list doesn't
    // have it — without adopting it here the chat header can't name it.
    fetchMock.mockImplementation(async (url: unknown) =>
      String(url).includes("/api/sessions/s1") &&
      !String(url).includes("bg-task-summaries")
        ? new Response(
            JSON.stringify({
              id: "s1",
              name: "Build: Habit Tracker",
              working_dir: "/tmp/apps/habit-tracker",
              status: "idle",
              origin: "application",
              agent_id: "ag1",
              messages: [{ role: "user", type: "text", content: "brief" }],
              dispatch_state: { generation: "application-test", revision: 0, paused: false, active_request_id: null, active_operation: null, items: [] },
              pending_questions: [],
              next_message_seq: 1,
            }),
            { status: 200, headers: { "Content-Type": "application/json" } }
          )
        : new Response("[]", {
            status: 200,
            headers: { "Content-Type": "application/json" },
          })
    );
    useSessionStore.setState({ sessions: [] });
    mount(application());
    openIterate();
    fireEvent.click(screen.getByTitle("Open the build session with Octo"));

    await waitFor(() =>
      expect(useSessionStore.getState().sessions.map((s) => s.id)).toEqual(["s1"])
    );
    const added = useSessionStore.getState().sessions[0] as Record<string, unknown>;
    expect(added.name).toBe("Build: Habit Tracker");
    // Detail-only fields must not leak into the list shape.
    expect(added.messages).toBeUndefined();
    expect(added.next_message_seq).toBeUndefined();
    expect(useSessionStore.getState().messages["s1"]).toHaveLength(1);
  });

  it("keeps the page free of chrome — no composer bar under the app", () => {
    const { container } = mount(application());
    // The bar used to cost ~60px of every application, forever, to serve
    // something you do rarely.
    expect(container.querySelector(".application-compose")).toBeNull();
    expect(screen.queryByPlaceholderText(/Ask Octo for a change/)).toBeNull();
    expect(container.querySelector(".btn-application-iterate")).toBeTruthy();
  });

  it("closes the iterate panel on Escape without sending", () => {
    mount(application());
    openIterate();
    fireEvent.change(screen.getByPlaceholderText(/Ask Octo for a change/), {
      target: { value: "half a thought" },
    });
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByPlaceholderText(/Ask Octo for a change/)).toBeNull();
    expect(
      fetchMock.mock.calls.some(([u]) => String(u).includes("/build"))
    ).toBe(false);
  });

  it("gives the focused panel Escape before another keyboard-opened panel", () => {
    mount(application({ backend: { state: "running", port: 8080 } }));
    // Keyboard button activation emits click without an outside mousedown.
    fireEvent.click(screen.getByTitle("Backend process"));
    openIterate();
    expect(screen.getAllByRole("dialog")).toHaveLength(2);
    const box = screen.getByPlaceholderText(/Ask Octo for a change/);
    box.focus();
    fireEvent.keyDown(box, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: /Ask Octo/ })).toBeNull();
    expect(screen.getByRole("dialog", { name: "Backend" })).toBeVisible();

    // A trigger and focus outside either panel retain the closing affordance.
    const trigger = screen.getByTitle("Backend process");
    trigger.focus();
    fireEvent.keyDown(trigger, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
    openIterate();
    screen.getByLabelText("Reload the app").focus();
    fireEvent.keyDown(document.activeElement!, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("lists the app's own agent conversations, and opens one", async () => {
    useSessionStore.setState({
      sessions: [
        {
          id: "c1",
          name: "SmartReader — 09:12",
          origin: "app",
          app_id: "a1",
          agent_id: "ag1",
          created_at: "2026-01-02T00:00:00Z",
        },
        // Another app's thread, and an ordinary session: neither is ours.
        { id: "c2", name: "Other app", origin: "app", app_id: "zz", agent_id: "ag1", created_at: "2026-01-03T00:00:00Z" },
        { id: "s9", name: "my own chat", origin: "user", agent_id: "ag1", created_at: "2026-01-04T00:00:00Z" },
      ] as unknown as ReturnType<typeof useSessionStore.getState>["sessions"],
    });
    const { container } = mount(application());

    // Radix opens on pointerdown, which jsdom doesn't synthesize; the
    // keyboard path is equivalent (and what a keyboard user takes).
    fireEvent.keyDown(container.querySelector(".btn-application-chats")!, {
      key: "Enter",
    });
    const items = await screen.findAllByText(/SmartReader — 09:12/);
    expect(items).toHaveLength(1);
    expect(screen.queryByText("Other app")).toBeNull();
    expect(screen.queryByText("my own chat")).toBeNull();

    fireEvent.click(items[0]);
    await waitFor(() =>
      expect(useSessionStore.getState().activeSessionId).toBe("c1")
    );
  });

  it("offers no conversations menu before the app has had any", () => {
    useSessionStore.setState({ sessions: [] });
    const { container } = mount(application());
    expect(container.querySelector(".btn-application-chats")).toBeNull();
  });

  it("degrades gracefully when the application is gone", () => {
    useSessionStore.setState({
      applications: [],
      activeApplicationId: "ghost",
      mainView: "application",
    });
    render(<ApplicationView onToggleSidebar={() => {}} />);
    expect(screen.getByText(/no longer available/)).toBeTruthy();
  });

  it("keeps the iframe open with a non-blocking alert when status is ready and latest_build is failed/interrupted/unconfirmed", () => {
    for (const [state, label, msg] of [
      ["failed", "Build failed", "Syntax error in script"],
      ["interrupted", "Interrupted", "Withdrawn before execution started."],
      ["unconfirmed", "Unconfirmed", "The build ended without a confirmed result."],
    ] as const) {
      const { container, unmount } = mount(application({
        status: "ready",
        error: null,
        latest_build: { state, request_id: `req-${state}`, error: msg },
      }));
      expect(container.querySelector("iframe.application-frame")).toBeTruthy();
      expect(screen.getByRole("alert").textContent).toContain(msg);
      expect(container.querySelector(".app-status-label")?.textContent).toBe(label);
      unmount();
    }
  });

  it("reports entrypoint error first, distinct build error second, and deduplicates identical errors", () => {
    const distinct = mount(application({
      status: "failed",
      error: "index.html is unavailable.",
      latest_build: { state: "failed", request_id: "r1", error: "Syntax error" },
    }));
    expect(distinct.container.querySelector(".application-error")?.textContent).toBe(
      "index.html is unavailable. · Syntax error"
    );
    distinct.unmount();

    const duplicate = mount(application({
      status: "failed",
      error: "index.html is unavailable.",
      latest_build: { state: "failed", request_id: "r1", error: "index.html is unavailable." },
    }));
    expect(duplicate.container.querySelector(".application-error")?.textContent).toBe(
      "index.html is unavailable."
    );
    duplicate.unmount();
  });

  it("keeps iframe closed with finishing copy while retiring a committed terminal", () => {
    const { container } = mount(application({
      status: "building",
      latest_build: { state: "succeeded", request_id: "r1", error: null },
    }));
    expect(container.querySelector("iframe.application-frame")).toBeNull();
    expect(screen.getByText(/Finishing Habit Tracker/)).toBeTruthy();
  });

  it("removes the Build session link immediately when session unbind updates the app", () => {
    mount(application({ session_id: "s1" }));
    openIterate();
    expect(screen.getByRole("button", { name: "Build session" })).toBeTruthy();
    act(() => {
      useSessionStore.setState({
        applications: [application({ session_id: null, latest_build: { state: "unknown", request_id: null, error: null } })],
      });
    });
    expect(screen.queryByRole("button", { name: "Build session" })).toBeNull();
  });

  it("reloads the iframe on building to ready transition even when last_built_at is unchanged", () => {
    const { container } = mount(application({
      status: "ready",
      last_built_at: "2026-01-01T00:00:00Z",
    }));
    const initialSrc = container.querySelector("iframe.application-frame")!.getAttribute("src");
    act(() => {
      useSessionStore.setState({
        applications: [application({
          status: "building",
          last_built_at: "2026-01-01T00:00:00Z",
        })],
      });
    });
    expect(container.querySelector("iframe.application-frame")).toBeNull();
    act(() => {
      useSessionStore.setState({
        applications: [application({
          status: "ready",
          last_built_at: "2026-01-01T00:00:00Z",
        })],
      });
    });
    const reopenedSrc = container.querySelector("iframe.application-frame")!.getAttribute("src");
    expect(reopenedSrc).toBeTruthy();
    expect(reopenedSrc).not.toEqual(initialSrc);
  });
});
