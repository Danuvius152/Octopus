import { describe, expect, it } from "vitest";
import { readPlainJson } from "../api/http";
import { errorMessage, formatBytes } from "./utils";

describe("formatBytes", () => {
  it("formats bytes, kilobytes, and megabytes matching existing display units", () => {
    expect(formatBytes(0)).toBe("0 B");
    expect(formatBytes(1023)).toBe("1023 B");
    expect(formatBytes(1024)).toBe("1.0 KB");
    expect(formatBytes(1536)).toBe("1.5 KB");
    expect(formatBytes(1024 * 1024)).toBe("1.0 MB");
    expect(formatBytes(Math.round(1.5 * 1024 * 1024))).toBe("1.5 MB");
  });
});

describe("errorMessage", () => {
  it("returns Error.message or the provided fallback", () => {
    expect(errorMessage(new Error("boom"), "fallback")).toBe("boom");
    expect(errorMessage("raw string", "fallback")).toBe("fallback");
    expect(errorMessage(null, "fallback")).toBe("fallback");
    expect(errorMessage({ detail: "ignored" }, "fallback")).toBe("fallback");
  });
});

describe("readPlainJson", () => {
  it("parses ok JSON responses", async () => {
    const res = new Response(JSON.stringify({ ok: true }), { status: 200 });
    expect(await readPlainJson<{ ok: boolean }>(res)).toEqual({ ok: true });
  });

  it("throws string detail or HTTP status for non-ok responses", async () => {
    await expect(readPlainJson(new Response(JSON.stringify({ detail: "Denied" }), { status: 403 })))
      .rejects.toThrow("Denied");
    await expect(readPlainJson(new Response(JSON.stringify({ detail: { code: "E" } }), { status: 422 })))
      .rejects.toThrow("HTTP 422");
    await expect(readPlainJson(new Response("not json", { status: 502 })))
      .rejects.toThrow("HTTP 502");
  });
});
