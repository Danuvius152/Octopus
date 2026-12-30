import { afterEach, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useSessionStore } from "../stores/sessionStore";
import { TranscriptIntegrityNotice } from "./TranscriptIntegrityNotice";

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("exports original bytes with session-scoped authentication and defers Blob URL revocation", async () => {
  vi.useFakeTimers();
  useSessionStore.setState({ token: "owner-token" });
  const original = new Blob(['{"id":1,"seq":4}\n{"id":2,"seq":4}\n']);
  const fetch = vi.fn().mockResolvedValue({ ok: true, blob: async () => original });
  const create = vi.fn().mockReturnValue("blob:history");
  const revoke = vi.fn();
  vi.stubGlobal("fetch", fetch);
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = create;
    static revokeObjectURL = revoke;
  });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  render(<TranscriptIntegrityNotice sessionId="damaged" />);
  expect(screen.getByRole("alert").textContent).toContain("original rows are preserved");
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Export all original rows" }));
    await Promise.resolve();
  });
  expect(click).toHaveBeenCalledOnce();
  expect(fetch).toHaveBeenCalledWith("/api/sessions/damaged/transcript-export", {
    headers: { Authorization: "Bearer owner-token" },
    signal: expect.any(AbortSignal),
  });
  expect(create).toHaveBeenCalledWith(expect.objectContaining({ size: original.size, type: "application/octet-stream" }));
  expect(revoke).not.toHaveBeenCalled();

  await act(async () => {
    await vi.advanceTimersByTimeAsync(60_000);
  });
  expect(revoke).toHaveBeenCalledWith("blob:history");
});

it("aborts an in-flight export on unmount without clicking a download link", async () => {
  useSessionStore.setState({ token: "owner-token" });
  let capturedSignal: AbortSignal | undefined;
  let resolveFetch!: (res: { ok: boolean; blob: () => Promise<Blob> }) => void;
  const fetch = vi.fn((_url: RequestInfo | URL, init?: RequestInit) => {
    capturedSignal = init?.signal ?? undefined;
    return new Promise<{ ok: boolean; blob: () => Promise<Blob> }>((resolve) => {
      resolveFetch = resolve;
    });
  });
  const create = vi.fn().mockReturnValue("blob:stale");
  vi.stubGlobal("fetch", fetch);
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = create;
    static revokeObjectURL = vi.fn();
  });
  const click = vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});

  const view = render(<TranscriptIntegrityNotice sessionId="damaged" />);
  fireEvent.click(screen.getByRole("button", { name: "Export all original rows" }));
  await waitFor(() => expect(fetch).toHaveBeenCalledOnce());

  view.unmount();
  expect(capturedSignal?.aborted).toBe(true);

  await act(async () => {
    resolveFetch({ ok: true, blob: async () => new Blob(["late"]) });
    await Promise.resolve();
  });
  expect(create).not.toHaveBeenCalled();
  expect(click).not.toHaveBeenCalled();
});

it("retains the notice and offers a retry when export fails", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false }));
  render(<TranscriptIntegrityNotice sessionId="damaged" />);
  fireEvent.click(screen.getByRole("button"));
  expect(await screen.findByText("Could not export this transcript. Try again.")).toBeTruthy();
  expect(screen.getByRole("button").hasAttribute("disabled")).toBe(false);
});
