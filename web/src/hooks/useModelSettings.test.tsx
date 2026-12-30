import { afterEach, describe, expect, it, vi } from "vitest";
import { render, waitFor } from "@testing-library/react";
import { useModelSettings } from "./useModelSettings";
import { useSessionStore } from "../stores/sessionStore";

function Probe({ credential }: { credential?: string }) {
  useModelSettings("antigravity-cli", credential, true, [], {});
  return null;
}

describe("useModelSettings", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it.each([
    [undefined, "?candidates_only=true"],
    ["id & one", "?credential_id=id+%26+one&candidates_only=true"],
  ])("preserves the candidate query for credential %s", async (credential, expected) => {
    useSessionStore.setState({ token: "tok", accountGeneration: 1 });
    const urls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      urls.push(String(input));
      return new Response(JSON.stringify({ models: [], revision: "r1", source: "cached" }), { status: 200 });
    }));
    render(<Probe credential={credential} />);
    await waitFor(() => expect(urls.some((url) => url.includes("candidates_only=true"))).toBe(true));
    expect(urls.find((url) => url.includes("candidates_only=true"))).toBe(
      "/api/backends/antigravity-cli/models" + expected
    );
  });
});
