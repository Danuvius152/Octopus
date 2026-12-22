/** Parse and validate external URLs before auto-opening or rendering links. */
export function parseExternalHttpUrl(
  raw: unknown,
  opts: { httpsOnly?: boolean } = {},
): URL | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;
  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return null;
  }
  const allowed = opts.httpsOnly ? parsed.protocol === "https:" : parsed.protocol === "https:" || parsed.protocol === "http:";
  if (!allowed) return null;
  if (parsed.username || parsed.password) return null;
  return parsed;
}

function matchOrigin(raw: unknown, origin: string): string | null {
  const parsed = parseExternalHttpUrl(raw, { httpsOnly: true });
  return parsed && parsed.origin === origin ? parsed.toString() : null;
}

const BUILTIN_AUTHORIZE_ORIGINS: Record<string, string> = {
  gmail: "https://accounts.google.com",
  github: "https://github.com",
};

const BUILTIN_SETUP_ORIGINS: Record<string, string> = {
  gmail: "https://console.cloud.google.com",
  github: "https://github.com",
};

export function isBuiltinConnectorKind(kind: string): boolean {
  return Object.hasOwn(BUILTIN_AUTHORIZE_ORIGINS, kind);
}

export function validateClaudeLoginUrl(raw: unknown): string | null {
  return matchOrigin(raw, "https://claude.ai");
}

export function validateCodexVerificationUrl(raw: unknown): string | null {
  return matchOrigin(raw, "https://auth.openai.com");
}

export function validateConnectorAuthorizeUrl(
  kind: string,
  raw: unknown,
  configuredAuthorizeUrl?: string | null,
): string | null {
  const builtinOrigin = Object.hasOwn(BUILTIN_AUTHORIZE_ORIGINS, kind)
    ? BUILTIN_AUTHORIZE_ORIGINS[kind]
    : undefined;
  if (builtinOrigin) return matchOrigin(raw, builtinOrigin);

  const configured = parseExternalHttpUrl(configuredAuthorizeUrl);
  const candidate = parseExternalHttpUrl(raw);
  if (!configured || !candidate) return null;
  return candidate.origin === configured.origin ? candidate.toString() : null;
}

export function validateConnectorSetupUrl(kind: string, raw: unknown): string | null {
  const builtinOrigin = Object.hasOwn(BUILTIN_SETUP_ORIGINS, kind)
    ? BUILTIN_SETUP_ORIGINS[kind]
    : undefined;
  if (builtinOrigin) return matchOrigin(raw, builtinOrigin);
  return parseExternalHttpUrl(raw)?.toString() ?? null;
}
