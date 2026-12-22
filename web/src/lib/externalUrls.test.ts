import { describe, expect, it } from "vitest";
import {
  parseExternalHttpUrl,
  validateClaudeLoginUrl,
  validateCodexVerificationUrl,
  validateConnectorAuthorizeUrl,
  validateConnectorSetupUrl,
} from "./externalUrls";

describe("parseExternalHttpUrl", () => {
  it("accepts http and https URLs without credentials", () => {
    expect(parseExternalHttpUrl("https://example.com/auth?a=1")?.toString()).toBe("https://example.com/auth?a=1");
    expect(parseExternalHttpUrl("http://127.0.0.1:8080/authorize")?.toString()).toBe("http://127.0.0.1:8080/authorize");
  });

  it.each([
    "",
    "   ",
    null,
    undefined,
    "/relative/path",
    "//evil.example/path",
    "javascript:alert(1)",
    "JAVASCRIPT:alert(1)",
    "data:text/html,<script>alert(1)</script>",
    "file:///etc/passwd",
    "blob:https://example.com/123",
    "vbscript:msgbox(1)",
    "https://user:pass@example.com/auth",
    "https://user@example.com/auth",
    "not a url",
  ])("rejects unsafe or invalid URL %j", (raw) => {
    expect(parseExternalHttpUrl(raw)).toBeNull();
  });

  it("rejects http when httpsOnly is true", () => {
    expect(parseExternalHttpUrl("http://claude.ai/oauth/authorize", { httpsOnly: true })).toBeNull();
  });
});

describe("provider login URL validators", () => {
  it("validates Claude login URLs to https://claude.ai", () => {
    expect(validateClaudeLoginUrl("https://claude.ai/oauth/authorize?state=abc")).toBe(
      "https://claude.ai/oauth/authorize?state=abc",
    );
    expect(validateClaudeLoginUrl("https://claude.ai.evil.test/oauth/authorize")).toBeNull();
    expect(validateClaudeLoginUrl("http://claude.ai/oauth/authorize")).toBeNull();
    expect(validateClaudeLoginUrl("javascript:alert(1)")).toBeNull();
    expect(validateClaudeLoginUrl("data:text/html,hi")).toBeNull();
    expect(validateClaudeLoginUrl("file:///tmp/x")).toBeNull();
  });

  it("validates Codex verification URLs to https://auth.openai.com", () => {
    expect(validateCodexVerificationUrl("https://auth.openai.com/codex/device")).toBe(
      "https://auth.openai.com/codex/device",
    );
    expect(validateCodexVerificationUrl("https://evil.example/codex/device")).toBeNull();
    expect(validateCodexVerificationUrl("http://auth.openai.com/codex/device")).toBeNull();
    expect(validateCodexVerificationUrl("javascript:alert(1)")).toBeNull();
    expect(validateCodexVerificationUrl("data:text/html,hi")).toBeNull();
    expect(validateCodexVerificationUrl("file:///tmp/x")).toBeNull();
  });

  it("validates built-in connector authorize URLs by provider origin", () => {
    expect(validateConnectorAuthorizeUrl("gmail", "https://accounts.google.com/o/oauth2/v2/auth?x=1")).toBe(
      "https://accounts.google.com/o/oauth2/v2/auth?x=1",
    );
    expect(validateConnectorAuthorizeUrl("gmail", "https://evil.example/auth")).toBeNull();
    expect(validateConnectorAuthorizeUrl("gmail", "http://accounts.google.com/o/oauth2/v2/auth")).toBeNull();

    expect(validateConnectorAuthorizeUrl("github", "https://github.com/login/oauth/authorize?state=1")).toBe(
      "https://github.com/login/oauth/authorize?state=1",
    );
    expect(validateConnectorAuthorizeUrl("github", "https://github.com.evil.example/login/oauth/authorize")).toBeNull();
    expect(validateConnectorAuthorizeUrl("github", "javascript:alert(1)")).toBeNull();
  });

  it("validates custom connector authorize URLs strictly against the configured origin", () => {
    expect(
      validateConnectorAuthorizeUrl("linear", "https://linear.app/oauth/authorize?state=1", "https://linear.app/oauth/authorize"),
    ).toBe("https://linear.app/oauth/authorize?state=1");
    expect(
      validateConnectorAuthorizeUrl("local", "http://127.0.0.1:9999/authorize?state=1", "http://127.0.0.1:9999/oauth"),
    ).toBe("http://127.0.0.1:9999/authorize?state=1");
    expect(
      validateConnectorAuthorizeUrl("linear", "https://attacker.example/oauth/authorize", "https://linear.app/oauth/authorize"),
    ).toBeNull();
    expect(
      validateConnectorAuthorizeUrl("linear", "https://linear.app/oauth/authorize", null),
    ).toBeNull();
    expect(
      validateConnectorAuthorizeUrl("linear", "javascript:alert(1)", "https://linear.app/oauth/authorize"),
    ).toBeNull();
    expect(
      validateConnectorAuthorizeUrl("linear", "https://linear.app/oauth/authorize", "javascript:alert(1)"),
    ).toBeNull();
  });

  it("validates connector setup URLs", () => {
    expect(validateConnectorSetupUrl("gmail", "https://console.cloud.google.com/apis/credentials")).toBe(
      "https://console.cloud.google.com/apis/credentials",
    );
    expect(validateConnectorSetupUrl("gmail", "https://evil.example/apis")).toBeNull();
    expect(validateConnectorSetupUrl("github", "https://github.com/settings/developers")).toBe(
      "https://github.com/settings/developers",
    );
    expect(validateConnectorSetupUrl("github", "javascript:alert(1)")).toBeNull();
    expect(validateConnectorSetupUrl("custom", "https://custom.example/docs")).toBe(
      "https://custom.example/docs",
    );
    expect(validateConnectorSetupUrl("custom", "data:text/html,hi")).toBeNull();
    expect(validateConnectorSetupUrl("custom", "file:///etc/passwd")).toBeNull();
  });
});
