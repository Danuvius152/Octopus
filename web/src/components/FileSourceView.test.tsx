import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { FileSourceView } from "./FileSourceView";

describe("FileSourceView", () => {
  afterEach(() => {
    cleanup();
    document.getSelection()?.removeAllRanges();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  function source() {
    const workers: FakeWorker[] = [];
    class FakeWorker {
      onmessage: ((event: MessageEvent<string>) => void) | null = null;
      onerror: (() => void) | null = null;
      terminate = vi.fn();
      postMessage = vi.fn();
      constructor() {
        workers.push(this);
      }
    }
    vi.stubGlobal("Worker", FakeWorker);
    // Mount React's own document event handlers before observing this view.
    const mounted = render(<></>);
    const addSpy = vi.spyOn(document, "addEventListener");
    const removeSpy = vi.spyOn(document, "removeEventListener");
    const view = (language = "ts", raw = "const a = 1;") =>
      <FileSourceView raw={raw} highlight language={language} onPosition={() => false} onSectionChange={() => {}} />;
    const expectDetached = () => {
      for (const [type, fn] of addSpy.mock.calls) {
        if (type === "selectionchange") expect(removeSpy).toHaveBeenCalledWith(type, fn);
      }
    };
    mounted.rerender(view());
    return { ...mounted, workers, view, expectDetached };
  }

  const result = new MessageEvent("message", { data: '<span class="hljs-keyword">const</span> a = 1;' });

  it("retires a failed worker and ignores a queued response after failure", () => {
    const { workers, container, expectDetached } = source();
    const late = workers[0].onmessage!;
    act(() => workers[0].onerror?.());
    expect(workers[0].terminate).toHaveBeenCalled();
    expectDetached();
    act(() => late(result));
    expect(container.querySelector(".hljs-keyword")).toBeNull();
    expect(container.textContent).toContain("const a = 1;");
  });

  it("keeps tokens bound to the current text and language through late responses", () => {
    const { workers, view, container, rerender, expectDetached } = source();
    const late = workers[0].onmessage!;
    rerender(view("js"));
    act(() => workers[1].onmessage?.(result));
    act(() => late(result));
    expect(container.querySelector(".hljs-keyword")?.textContent).toBe("const");
    expectDetached();
    rerender(view("js", "hello world"));
    expect(container.querySelector(".hljs-keyword")).toBeNull();
    expect(container.querySelector("[data-line='1']")?.textContent).toBe("hello world");
  });

  it.each(["apply", "unmount"])("preserves selected text until %s and releases the listener", (end) => {
    const { workers, container, unmount, expectDetached } = source();
    const range = document.createRange();
    range.setStart(container.querySelector("[data-line='1']")!.firstChild!, 0);
    range.setEnd(range.startContainer, 5);
    const selection = document.getSelection()!;
    selection.addRange(range);
    act(() => workers[0].onmessage?.(result));
    expect(container.querySelector(".hljs-keyword")).toBeNull();
    const setData = vi.fn();
    fireEvent.copy(range.startContainer, { clipboardData: { setData } });
    expect(setData).toHaveBeenCalledWith("text/plain", "const");
    if (end === "unmount") {
      const late = workers[0].onmessage!;
      unmount();
      act(() => late(result));
    }
    selection.removeAllRanges();
    fireEvent(document, new Event("selectionchange"));
    if (end === "apply") expect(container.querySelector(".hljs-keyword")?.textContent).toBe("const");
    expectDetached();
  });
});
