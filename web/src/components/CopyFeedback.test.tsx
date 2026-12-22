import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { useSessionStore } from "../stores/sessionStore";
import { deferred } from "../test-support/deferred";
import { FileViewerDialog } from "./FileViewerDialog";
import { HarnessPage } from "./HarnessPage";

function installClipboard(writeText?: (text: string) => Promise<void>) {
  const previous = Object.getOwnPropertyDescriptor(navigator, "clipboard");
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: writeText ? { writeText } : undefined,
  });
  return () => {
    if (previous) Object.defineProperty(navigator, "clipboard", previous);
    else Reflect.deleteProperty(navigator, "clipboard");
  };
}

function stubMarkdownFile(body: string) {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const url = new URL(String(input));
    if (url.pathname.endsWith("/files/meta")) {
      return Response.json({
        path: "note.md",
        absolute_path: "/workspace/note.md",
        source: "/workspace",
        canonical_path_id: "note-id",
        canonical_directory: { path: ".", path_id: "/workspace" },
        kind: "markdown",
        size: body.length,
      });
    }
    return new Response(body);
  }));
}

async function openCodexDeviceFlow(loginId = "codex-1", code = "ABCD-1234") {
  vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
    const path = String(input);
    if (path.endsWith("/codex/start")) return Response.json({ login_id: loginId });
    if (path.endsWith(`/codex/${loginId}/status`)) {
      return Response.json({
        state: "pending",
        verification_url: "https://auth.openai.com/codex/device",
        user_code: code,
      });
    }
    return Response.json([]);
  }));
  await act(async () => { render(<HarnessPage onToggleSidebar={() => {}} />); });
  fireEvent.click(screen.getByText("Sign in to Claude Code or Codex"));
  fireEvent.click(screen.getByRole("button", { name: /Codex.*Sign in with ChatGPT/ }));
  fireEvent.change(screen.getByLabelText("Label"), { target: { value: "Work" } });
  await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Continue" })); });
  await act(async () => { await vi.advanceTimersByTimeAsync(600); });
  return screen.getByRole("button", { name: /copy code/i });
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  useSessionStore.setState(useSessionStore.getInitialState(), true);
});

describe("FileViewerDialog copy feedback", () => {
  it("manages consecutive, failing, and stale code-block copy feedback accurately", async () => {
    const first = deferred<void>();
    const second = deferred<void>();
    const writeText = vi.fn<() => Promise<void>>()
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(second.promise)
      .mockResolvedValueOnce(undefined)
      .mockResolvedValueOnce(undefined)
      .mockRejectedValueOnce(new Error("denied"));
    const restore = installClipboard(writeText);
    try {
      stubMarkdownFile("```ts\nconst answer = 42;\n```\n");
      useSessionStore.setState({ token: "viewer-token" });
      useSessionStore.getState().openViewer("s1", "note.md");
      render(<FileViewerDialog />);
      const button = await screen.findByRole("button", { name: "Copy code" });
      vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });

      // Copy #1 starts (slow), Copy #2 starts and fails -> late #1 resolution must be ignored.
      await act(async () => { fireEvent.click(button); });
      await act(async () => { fireEvent.click(button); });
      await act(async () => { second.reject(new Error("second failed")); });
      expect(screen.getByRole("button", { name: "Copy code" })).toBeVisible();
      await act(async () => { first.resolve(); });
      expect(screen.getByRole("button", { name: "Copy code" })).toBeVisible();

      // Consecutive successes: second click extends the 1400ms reset timer.
      await act(async () => { fireEvent.click(button); });
      expect(screen.getByRole("button", { name: "Copied" })).toBeVisible();
      await act(async () => { vi.advanceTimersByTime(1000); });
      await act(async () => { fireEvent.click(button); });
      await act(async () => { vi.advanceTimersByTime(600); });
      expect(screen.getByRole("button", { name: "Copied" })).toBeVisible();

      // Subsequent failure takes over immediately and clears Copied.
      await act(async () => { fireEvent.click(button); });
      expect(screen.getByRole("button", { name: "Copy code" })).toBeVisible();

      // Advance past reset timer cleanly.
      await act(async () => { vi.advanceTimersByTime(2000); });
      expect(screen.getByRole("button", { name: "Copy code" })).toBeVisible();
    } finally {
      restore();
    }
  });

  it("ignores stale copy status from an earlier path/command copy", async () => {
    const first = deferred<void>();
    const writeText = vi.fn<() => Promise<void>>()
      .mockReturnValueOnce(first.promise)
      .mockResolvedValueOnce(undefined);
    const restore = installClipboard(writeText);
    try {
      stubMarkdownFile("# Hello\n");
      useSessionStore.setState({ token: "viewer-token" });
      useSessionStore.getState().openViewer("s1", "note.md");
      render(<FileViewerDialog />);
      const copyPath = await screen.findByRole("button", { name: "Copy path" });
      const copyCmd = screen.getByRole("button", { name: "Copy /showme command" });
      await act(async () => { fireEvent.click(copyPath); });
      await act(async () => { fireEvent.click(copyCmd); });
      expect(await screen.findByRole("status")).toHaveTextContent("Command copied.");
      await act(async () => { first.resolve(); });
      expect(screen.getByRole("status")).toHaveTextContent("Command copied.");
    } finally {
      restore();
    }
  });
});

describe("HarnessPage Codex device code copy feedback", () => {
  it("never reports copied when clipboard rejects or is unavailable", async () => {
    useSessionStore.setState({ token: "account-token" });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const restoreMissing = installClipboard(undefined);
    try {
      const btn = await openCodexDeviceFlow("codex-missing");
      await act(async () => { fireEvent.click(btn); });
      expect(screen.queryByRole("button", { name: "Copied code" })).toBeNull();
      expect(btn.querySelector("svg.tabler-icon-check")).toBeNull();
    } finally {
      restoreMissing();
    }
    cleanup();

    const restoreReject = installClipboard(vi.fn().mockRejectedValue(new Error("denied")));
    try {
      const btn = await openCodexDeviceFlow("codex-reject");
      await act(async () => { fireEvent.click(btn); });
      expect(screen.queryByRole("button", { name: "Copied code" })).toBeNull();
      expect(btn.querySelector("svg.tabler-icon-check")).toBeNull();
    } finally {
      restoreReject();
    }
  });

  it("extends timer on consecutive copies, clears on failure, and isolates closed/new login instances", async () => {
    useSessionStore.setState({ token: "account-token" });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const stale = deferred<void>();
    const writeText = vi.fn<() => Promise<void>>()
      .mockResolvedValueOnce(undefined)
      .mockResolvedValueOnce(undefined)
      .mockRejectedValueOnce(new Error("denied"))
      .mockReturnValueOnce(stale.promise);
    const restore = installClipboard(writeText);
    try {
      const btn = await openCodexDeviceFlow("codex-a", "AAAA-1111");
      // Consecutive successes extend 1500ms timer.
      await act(async () => { fireEvent.click(btn); });
      expect(screen.getByRole("button", { name: "Copied code" })).toBeVisible();
      await act(async () => { vi.advanceTimersByTime(1000); });
      await act(async () => { fireEvent.click(btn); });
      await act(async () => { vi.advanceTimersByTime(800); });
      expect(screen.getByRole("button", { name: "Copied code" })).toBeVisible();
      // Subsequent rejection immediately clears copied state.
      await act(async () => { fireEvent.click(btn); });
      expect(screen.queryByRole("button", { name: "Copied code" })).toBeNull();

      // Start a pending copy, close the dialog, open a new Codex login, then resolve the old copy.
      await act(async () => { fireEvent.click(btn); });
      fireEvent.click(screen.getAllByRole("button", { name: "Close" })[0]);
      vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input);
        if (path.endsWith("/codex/start")) return Response.json({ login_id: "codex-b" });
        if (path.endsWith("/codex/codex-b/status")) {
          return Response.json({
            state: "pending",
            verification_url: "https://auth.openai.com/codex/device",
            user_code: "BBBB-2222",
          });
        }
        return Response.json([]);
      }));
      fireEvent.click(screen.getByText("Sign in to Claude Code or Codex"));
      fireEvent.click(screen.getByRole("button", { name: /Codex.*Sign in with ChatGPT/ }));
      fireEvent.change(screen.getByLabelText("Label"), { target: { value: "Second" } });
      await act(async () => { fireEvent.click(screen.getByRole("button", { name: "Continue" })); });
      await act(async () => { await vi.advanceTimersByTimeAsync(600); });
      await act(async () => { stale.resolve(); });
      expect(screen.queryByRole("button", { name: "Copied code" })).toBeNull();
      expect(screen.getByRole("button", { name: "Copy code" })).toBeVisible();
    } finally {
      restore();
    }
  });
});
