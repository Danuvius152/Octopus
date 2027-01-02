import { useSyncExternalStore } from "react";

/** Single navigation breakpoint matching Tailwind's `md:` utility prefix. */
export const DESKTOP_SIDEBAR_MEDIA = "(min-width: 48rem)";

export function isDesktopSidebarViewport(): boolean {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
    return true;
  }
  return window.matchMedia(DESKTOP_SIDEBAR_MEDIA).matches;
}

export function isMobileDrawerViewport(): boolean {
  return !isDesktopSidebarViewport();
}

export function subscribeDesktopSidebar(listener: (isDesktop: boolean) => void): () => void {
  if (typeof window === "undefined" || typeof window.matchMedia !== "function") {
    return () => {};
  }
  const media = window.matchMedia(DESKTOP_SIDEBAR_MEDIA);
  const onChange = (event: MediaQueryListEvent) => listener(event.matches);
  media.addEventListener("change", onChange);
  return () => media.removeEventListener("change", onChange);
}

function subscribeStore(onChange: () => void): () => void {
  return subscribeDesktopSidebar(onChange);
}

/** True while the viewport uses the mobile drawer layout (`width < 48rem`). */
export function useIsMobileDrawer(): boolean {
  return useSyncExternalStore(subscribeStore, isMobileDrawerViewport, () => false);
}
