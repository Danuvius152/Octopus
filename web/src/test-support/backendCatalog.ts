import type { BackendCatalog } from "../api";

export function backendCatalogFixture(
  available = ["claude-code", "codex"], preferred = "claude-code",
): BackendCatalog {
  return {
    supported: ["claude-code", "codex"], available, default: preferred,
    models: { "claude-code": [], codex: [] },
    tool_policy: { "claude-code": { allow: false, deny: true }, codex: { allow: false, deny: false } },
    credential_style: { "claude-code": "env_secret", codex: "home_dir" },
    can_oneshot: { "claude-code": true, codex: true },
    oneshot_isolation: { "claude-code": "strict_tool_free", codex: "strict_tool_free" },
    display_name: { "claude-code": "Claude Code", codex: "Codex" },
    idle_policy: {
      "claude-code": { hard_seconds: 300, soft_seconds: null, source: "default", global_below_profile: false,
        profile_hard_seconds: null, profile_soft_seconds: null },
      codex: { hard_seconds: 300, soft_seconds: null, source: "default", global_below_profile: false,
        profile_hard_seconds: null, profile_soft_seconds: null },
    },
    overall_limit_seconds: 0,
  };
}

export function antigravityCatalogFixture(): BackendCatalog {
  const base = backendCatalogFixture();
  const kind = "antigravity-cli";
  return {
    ...base, supported: [...base.supported, kind],
    models: { ...base.models, [kind]: [] },
    tool_policy: { ...base.tool_policy, [kind]: { allow: false, deny: false } },
    credential_style: { ...base.credential_style, [kind]: "host_native" },
    can_oneshot: { ...base.can_oneshot, [kind]: false },
    oneshot_isolation: { ...base.oneshot_isolation, [kind]: null },
    display_name: { ...base.display_name, [kind]: "Antigravity" },
    idle_policy: { ...base.idle_policy, [kind]: {
      hard_seconds: 1800, soft_seconds: 300, source: "profile", global_below_profile: false,
      profile_hard_seconds: 1800, profile_soft_seconds: 300,
    } },
  };
}
