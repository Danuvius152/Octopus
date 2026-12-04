import { accountFetch as fetch } from "../lib/accountFetch";
import { useEffect, useState } from "react";
import type { ModelSettings, SessionUpdate } from "../api";
import { useSessionStore } from "../stores/sessionStore";

export type RuntimeModelDefault = {
  backend: string;
  credential: string | null;
  name: string | null;
};

type ModelScope = {
  sessionId?: string;
  cwd?: string | null;
  model?: string | null;
  preview?: { mode: "saved" | "update" | "create"; settings: SessionUpdate };
  agentRevision?: string | null;
};
type CatalogRead = { controller: AbortController; result: Promise<ModelSettings>; readers: number };
const pendingCatalogs = new Map<string, CatalogRead>();

class ModelConfigurationConflict extends Error {
  readonly code: string;

  constructor(message: string, code: string) {
    super(message);
    this.code = code;
  }
}

function readCatalog(key: string, url: string, token: string, backend: string) {
  let read = pendingCatalogs.get(key);
  if (!read) {
    const controller = new AbortController();
    const result = (async () => {
      const reply = await fetch(url, {
        headers: { Authorization: `Bearer ${token}` }, signal: controller.signal, cache: "no-store",
      });
      if (!reply.ok) {
        const detail = await reply.json().catch(() => ({}));
        if (reply.status === 409 && ["configuration_version_conflict", "engine_changed", "conversation_started"].includes(detail.detail?.code)) {
          throw new ModelConfigurationConflict(detail.detail.message, detail.detail.code);
        }
        throw new Error(typeof detail.detail === "string"
          ? `${backend}: ${detail.detail}` : `Could not load model settings (HTTP ${reply.status}).`);
      }
      const data: ModelSettings = await reply.json();
      if (!Array.isArray(data.models)) throw new Error("Could not load model settings.");
      return data;
    })();
    read = { controller, result, readers: 0 };
    const finished = () => {
      if (pendingCatalogs.get(key) === read) pendingCatalogs.delete(key);
    };
    pendingCatalogs.set(key, read);
    void result.then(finished, finished);
  }
  const current = read;
  current.readers += 1;
  return {
    result: current.result,
    release: () => {
      current.readers -= 1;
      if (!current.readers && pendingCatalogs.get(key) === current) {
        pendingCatalogs.delete(key);
        current.controller.abort();
      }
    },
  };
}

export function modelOption(catalog: ModelSettings | null, model?: string | null) {
  if (!catalog) return undefined;
  const id = model || catalog.default_model;
  return catalog.models?.find((item) => item.id === id) ?? catalog.saved_model_options?.find((item) => item.id === id);
}

export function codexDefaultReasoningEffort(catalog: ModelSettings | null, selectedModel?: ReturnType<typeof modelOption>) {
  return catalog?.default_reasoning_effort || selectedModel?.default_reasoning_effort;
}

export function effortSupport(catalog: ModelSettings | null, model?: string | null) {
  return modelOption(catalog, model)?.reasoning_effort_support ?? catalog?.reasoning_effort_support;
}

export function useModelSettings(
  backend: string, credentialId?: string | null, enabled = true, savedModels: readonly (string | null | undefined)[] = [],
  scope?: ModelScope,
) {
  const token = useSessionStore((s) => s.token);
  const account = useSessionStore((s) => s.accountGeneration);
  const canRead = enabled && !!token;
  const [retry, setRetry] = useState<{ url: string; version: number }>();
  const query = new URLSearchParams();
  if (credentialId) query.set("credential_id", credentialId);
  for (const model of new Set(savedModels)) if (model) query.append("saved_model", model);
  if (scope?.sessionId) query.set("session_id", scope.sessionId);
  if (scope?.cwd) query.set("cwd", scope.cwd);
  if (scope?.model !== undefined) query.set("model", scope.model ?? "");
  if (scope?.preview) query.set("preview", JSON.stringify(scope.preview));
  const url = `/api/backends/${encodeURIComponent(backend)}/models${query.size ? `?${query}` : ""}`;
  const version = retry?.url === url ? retry.version : 0;
  if (scope && version) query.set("refresh", "true");
  const requestUrl = `/api/backends/${encodeURIComponent(backend)}/models${query.size ? `?${query}` : ""}`;
  const key = JSON.stringify([url, token, account, canRead, version, scope?.agentRevision]);
  const empty = { catalog: null, error: null, conflict: null };
  const [result, setResult] = useState<{ key: string; catalog: ModelSettings | null; error: string | null; conflict: string | null }>({
    key, ...empty,
  });
  // Returning to a previous selection is a new read, even if the in-between
  // request never finished. Retire the previous value before enabling inputs.
  if (result.key !== key) setResult({ key, ...empty });
  useEffect(() => {
    if (!canRead || !token) return;
    let current = true;
    const read = readCatalog(key, requestUrl, token, backend);
    read.result
      .then((data) => {
        if (current) setResult({ key, catalog: data, error: data.catalog_error ?? null, conflict: null });
      })
      .catch((e: unknown) => {
        if (current) setResult({ key, catalog: null, error: e instanceof Error ? e.message : "Could not load model settings.",
          conflict: e instanceof ModelConfigurationConflict ? e.code : null });
      });
    return () => { current = false; read.release(); };
  }, [backend, canRead, token, key, requestUrl]);
  return {
    ...(canRead && result.key === key ? result : empty),
    loading: canRead && (result.key !== key || (!result.catalog && !result.error)),
    retry: () => setRetry((previous) => ({ url, version: (previous?.version ?? 0) + 1 })),
  };
}
