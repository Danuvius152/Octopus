import '@testing-library/jest-dom/vitest';
import { vi } from "vitest";

// Unit tests drive the commit and projection in one document. Chromium tests
// exercise the actual IndexedDB transaction across independent tabs.
vi.mock("./lib/browserLoginWrite", () => ({
  withBrowserLoginWrite: <T,>(write: () => T) => Promise.resolve(write()),
}));

// jsdom has no text layout. Browser tests supply the real selection rectangles.
Object.defineProperty(Range.prototype, "getClientRects", { configurable: true, value: () => [] });

// JSDOM omits Element.scrollBy. Virtuoso uses it after prepending a page;
// apply the offset immediately and publish the scroll event for its observer.
Element.prototype.scrollBy = function (optionsOrX: ScrollToOptions | number = {}, y: number = 0) {
  const { left = 0, top = 0 } = typeof optionsOrX === "number" ? { left: optionsOrX, top: y } : optionsOrX;
  this.scrollLeft += left;
  this.scrollTop += top;
  this.dispatchEvent(new Event("scroll"));
};
