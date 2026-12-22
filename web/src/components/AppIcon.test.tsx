/**
 * The icon an Application shows, and the order the three sources win in.
 * Before this existed every generated app rendered the same 🪟 even when its
 * own UI was fully branded.
 */

import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render } from "@testing-library/react";

import { AppIcon } from "./AppIcon";
import { useSessionStore } from "../stores/sessionStore";

afterEach(cleanup);

const app = (o: Record<string, unknown> = {}) =>
  ({
    id: "a1",
    icon: null,
    icon_src: null,
    last_built_at: "2026-09-15T10:00:00Z",
    ...o,
  }) as Parameters<typeof AppIcon>[0]["app"];

describe("AppIcon", () => {
  it("shows the user's emoji when they set one", () => {
    const { container } = render(<AppIcon app={app({ icon: "💠" })} />);
    expect(container.textContent).toBe("💠");
    expect(container.querySelector("img")).toBeNull();
  });

  it("prefers the user's emoji over the app's own icon", () => {
    // `icon` is the user's, `icon_src` is the app's. A rebuild discovers the
    // second and must never override the first.
    const { container } = render(
      <AppIcon app={app({ icon: "💠", icon_src: "icon.svg" })} />
    );
    expect(container.textContent).toBe("💠");
    expect(container.querySelector("img")).toBeNull();
  });

  it("serves a discovered file through the app's own URL, versioned", () => {
    const { container } = render(
      <AppIcon app={app({ icon_src: "assets/mark.svg" })} />
    );
    const img = container.querySelector("img");
    expect(img?.getAttribute("src")).toBe(
      "/apps/a1/assets/mark.svg?v=2026-09-15T10%3A00%3A00Z"
    );
  });

  it("encodes app id and each relative icon segment once while preserving directory hierarchy", () => {
    const { container } = render(
      <AppIcon app={app({ id: "app/1%20", icon_src: "assets/my icon%20file.svg" })} />
    );
    const img = container.querySelector("img");
    expect(img?.getAttribute("src")).toBe(
      "/apps/app%2F1%2520/assets/my%20icon%2520file.svg?v=2026-09-15T10%3A00%3A00Z"
    );
  });

  it("uses an inline data URI verbatim", () => {
    const uri = "data:image/svg+xml,%3Csvg%3E%3C/svg%3E";
    const { container } = render(<AppIcon app={app({ icon_src: uri })} />);
    expect(container.querySelector("img")?.getAttribute("src")).toBe(uri);
  });

  it("renders the icon as an image, never as inline markup", () => {
    // An app's icon is content we didn't write; an <img> can't execute a
    // script inside an SVG, inlined markup can.
    const { container } = render(
      <AppIcon app={app({ icon_src: "icon.svg" })} />
    );
    expect(container.querySelector("img")).not.toBeNull();
    expect(container.querySelector("svg")).toBeNull();
  });

  it("falls back to the window glyph when there is neither", () => {
    const { container } = render(<AppIcon app={app()} />);
    expect(container.textContent).toBe("🪟");
  });

  it("takes the large tile size when asked", () => {
    const { container } = render(<AppIcon app={app()} size="lg" />);
    expect(container.firstElementChild?.className).toContain("tile-lg");
  });
});

describe("AppIcon file requests", () => {
  it("falls back to the glyph when the image fails to load", () => {
    // A torn-image placeholder in the sidebar is worse than the fallback it
    // replaced — this is what a 401 or a deleted file looks like.
    const { container } = render(<AppIcon app={app({ icon_src: "gone.svg" })} />);
    const img = container.querySelector("img")!;
    fireEvent.error(img);
    expect(container.querySelector("img")).toBeNull();
    expect(container.textContent).toBe("🪟");
  });

  it("requests a new icon path or build version after the previous image failed", () => {
    const { container, rerender } = render(<AppIcon app={app({ icon_src: "gone.svg" })} />);
    fireEvent.error(container.querySelector("img")!);
    expect(container.querySelector("img")).toBeNull();

    rerender(<AppIcon app={app({ icon_src: "replacement.svg" })} />);
    expect(container.querySelector("img")?.getAttribute("src")).toContain("/replacement.svg?");
    fireEvent.error(container.querySelector("img")!);

    rerender(<AppIcon app={app({ icon_src: "replacement.svg", last_built_at: "new-build" })} />);
    expect(container.querySelector("img")?.getAttribute("src")).toBe("/apps/a1/replacement.svg?v=new-build");
  });

  it("mounts and remounts a file icon without writing a login cookie", () => {
    const current = useSessionStore.getState().token;
    useSessionStore.setState({ token: "stale-account-token" });
    const write = vi.spyOn(document, "cookie", "set");
    try {
      const { rerender } = render(<AppIcon key="old" app={app({ icon_src: "icon.svg" })} />);
      rerender(<AppIcon key="new" app={app({ icon_src: "icon.svg" })} />);
      expect(write).not.toHaveBeenCalled();
    } finally {
      write.mockRestore();
      useSessionStore.setState({ token: current });
    }
  });
});
