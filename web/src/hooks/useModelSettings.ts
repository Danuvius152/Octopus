import { accountFetch as fetch } from "../lib/accountFetch";
import { probeExitMessage } from "../lib/modelProbe";
import { useEffect, useEffectEvent, useState } from "react";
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
type Observation = { data: ModelSettings; expires: number | null; observed: number; revision: string | null };
type CatalogRead = { controller: AbortController; result: Promise<Observation>; readers: number };
const pendingCatalogs = new Map<string, CatalogRead>();

class ModelProbeUnavailable extends Error {}
class InvalidModelScope extends Error {}

class ModelConfigurationConflict extends InvalidModelScope {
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
      const started = performance.now();
      const reply = await fetch(url, {
        headers: { Authorization: `Bearer ${token}` }, signal: controller.signal, cache: "no-store",
      });
      if (!reply.ok) {
        const detail = await reply.json().catch(() => null) ?? {};
        if (reply.status === 409 && ["configuration_version_conflict", "engine_changed", "conversation_started"].includes(detail.detail?.code)) {
          throw new ModelConfigurationConflict(detail.detail.message, detail.detail.code);
        }
        if (reply.status === 503 && detail.detail?.code === "model_scope_changed") {
          throw new InvalidModelScope(detail.detail.message);
        }
        if (backend === "antigravity-cli" && [401, 403].includes(reply.status)) {
          throw new InvalidModelScope("Access changed. Check your sign-in and working directory before retrying.");
        }
        const reason = probeExitMessage(detail) ?? detail.detail;
        const message = typeof reason === "string"
          ? `${backend}: ${reason}` : `Could not load model settings (HTTP ${reply.status}).`;
        if (backend === "antigravity-cli" && reply.status === 503) throw new ModelProbeUnavailable(message);
        if ([400, 404, 409].includes(reply.status)) throw new InvalidModelScope(message);
        throw new Error(message);
      }
      const data: ModelSettings = await reply.json();
      if (!Array.isArray(data.models)) throw new Error("Could not load model settings.");
      const ttl = reply.headers?.get("X-Model-Valid-Ms") ?? null;
      return { data, expires: ttl === null ? null : started + Number(ttl),
        observed: Number(reply.headers?.get("X-Model-Observed")), revision: reply.headers?.get("X-Model-Revision") ?? null };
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

export function confirmedControls(catalog: ModelSettings | null, model?: string | null, effort?: string | null) {
  if (!catalog?.models_verified || !catalog.selected_model_verified || catalog.catalog_error) return false;
  const option = modelOption(catalog, model);
  if (!option) return false;
  if (option.reasoning_effort_support === "unsupported") return !effort;
  if (option.reasoning_effort_support !== "supported") return false;
  const value = effort || option.default_reasoning_effort;
  return !!value && !!option.reasoning_efforts?.includes(value);
}

type Lookup = {
  key: string;
  directory: string;
  revision: string | null;
  target: Observation | null;
  names: (Observation & { retained?: true }) | null;
  error: Error | null;
};

function latestNames(prior: Observation | null, read: Observation): Observation | null {
  const current = prior?.revision === read.revision ? prior : null;
  if (!read.expires || !read.data.models?.length || read.data.models_verified === false
    || (current && current.observed >= read.observed)) return current;
  const models = read.data.models.map(({ id, name }) => ({
    id, name, reasoning_effort_support: "unknown", service_tier_support: "unknown",
  } as const));
  return { ...read, data: { models, reasoning_effort_support: "unknown" } };
}

function failedLookup(value: Lookup, error: Error): Lookup {
  return { ...value, revision: null, target: null, names: null, error };
}

// Revisions are opaque. Arrival order cannot tell which runtime is current.
function observe(value: Lookup, read: Observation, kind: "names" | "target"): Lookup {
  if (value.error && !(value.error instanceof ModelProbeUnavailable)) return value;
  if (value.revision && read.revision && value.revision !== read.revision) {
    return failedLookup(value, new InvalidModelScope("Model settings changed. Retry to check the current settings."));
  }
  // Even an empty cache can identify the runtime of a parallel target.
  return { ...value, revision: read.revision ?? value.revision,
    target: kind === "target" ? read : value.target, names: latestNames(value.names, read) };
}

export function useModelSettings(
  backend: string, credentialId?: string | null, enabled = true, savedModels: readonly (string | null | undefined)[] = [],
  scope?: ModelScope,
) {
  const token = useSessionStore((s) => s.token);
  const account = useSessionStore((s) => s.accountGeneration);
  const canRead = enabled && !!token;
  const [retry, setRetry] = useState<{ key: string; version: number }>();
  const query = new URLSearchParams();
  if (credentialId) query.set("credential_id", credentialId);
  for (const model of new Set(savedModels)) if (model) query.append("saved_model", model);
  if (scope?.sessionId) query.set("session_id", scope.sessionId);
  if (scope?.cwd) query.set("cwd", scope.cwd);
  if (scope?.model !== undefined) query.set("model", scope.model ?? "");
  if (scope?.preview) query.set("preview", JSON.stringify(scope.preview));
  const url = `/api/backends/${encodeURIComponent(backend)}/models${query.size ? `?${query}` : ""}`;
  const editor = backend === "antigravity-cli" && scope?.preview?.mode !== "saved";
  const settings = scope?.preview?.settings;
  const directory = JSON.stringify([backend, token, account, canRead, credentialId, scope?.sessionId, scope?.cwd,
    scope?.agentRevision, scope?.preview?.mode, settings?.defaults_source, settings?.expected_backend,
    settings?.expected_configuration_version, settings?.credential_id]);
  const selection = JSON.stringify([url, directory]);
  if (retry && retry.key !== selection) setRetry(undefined);
  const version = retry?.key === selection ? retry.version : 0;
  if (scope && version) query.set("refresh", "true");
  const requestUrl = `/api/backends/${encodeURIComponent(backend)}/models${query.size ? `?${query}` : ""}`;
  const key = JSON.stringify([selection, version]);
  const empty = { key, directory, revision: null, target: null, names: null, error: null };
  const [result, setResult] = useState<Lookup>(empty);
  // Returning to a previous selection is a new read, even if the in-between
  // request never finished. Retire the previous value before enabling inputs.
  if (result.key !== key) {
    const keep = editor && result.directory === directory && result.names;
    setResult(keep ? { ...empty, revision: keep.revision, names: { ...keep, retained: true } } : empty);
  }
  const loading = canRead && !result.error && !result.target;
  const hasNames = useEffectEvent(() => !!result.names);
  // For a temporary probe failure recheck only the cached directory
  // under current grants, never the failed probe.
  const revalidate = result.error instanceof ModelProbeUnavailable;
  // Only names carried across a draft change defer this read. Names arriving
  // from the parallel target must leave an existing projection subscribed.
  const allowProjection = canRead && editor && (!result.error || revalidate) && !result.names?.retained;
  useEffect(() => {
    if (!allowProjection || !token || hasNames()) return;
    const read = readCatalog(key + (revalidate ? "/recheck" : "/names"), url + (url.includes("?") ? "&" : "?") + "candidates_only=true", token, backend);
    let current = true;
    void read.result.then((projection) => {
      if (!current) return;
      const live = projection.expires !== null && projection.expires > performance.now();
      if (!live && !projection.revision) return;
      const observation = live ? projection : { ...projection, expires: null };
      setResult((value) => value.key === key ? observe(value, observation, "names") : value);
    }, (error: unknown) => {
      // A transport failure leaves the target preview in charge.
      if (current && error instanceof InvalidModelScope) {
        setResult((value) => value.key === key ? failedLookup(value, error) : value);
      }
    });
    return () => { current = false; read.release(); };
  }, [backend, allowProjection, revalidate, token, key, url]);
  useEffect(() => {
    if (!loading || !token) return;
    let current = true;
    const read = readCatalog(key, requestUrl, token, backend);
    read.result
      .then((target) => {
        if (!current) return;
        if (editor && target.expires !== null && !(target.expires > performance.now())) {
          throw new ModelProbeUnavailable("Model verification expired. Retry to check the current settings.");
        }
        setResult((value) => value.key !== key || value.error ? value
          : editor ? observe(value, target, "target") : { ...value, target });
      })
      .catch((e: unknown) => {
        if (current) setResult((value) => value.key !== key || value.error ? value
          : failedLookup(value, e instanceof Error ? e : new Error("Could not load model settings.")));
      });
    return () => { current = false; read.release(); };
  }, [backend, loading, token, editor, key, requestUrl]);
  const target = result.target;
  const names = result.names;
  useEffect(() => {
    if (!editor || !target?.expires) return;
    const timer = window.setTimeout(() => {
      setResult((value) => value.target !== target ? value : { ...value, target: null,
        error: new Error("Model verification expired. Retry to check the current settings.") });
    }, Math.max(0, target.expires - performance.now()));
    return () => window.clearTimeout(timer);
  }, [editor, target]);
  useEffect(() => {
    if (!names?.expires) return;
    const timer = window.setTimeout(() => {
      setResult((value) => value.names === names ? { ...value, names: null } : value);
    }, Math.max(0, names.expires - performance.now()));
    return () => window.clearTimeout(timer);
  }, [names]);
  return {
    catalog: target?.data ?? null, menu: names?.data ?? target?.data ?? null,
    error: result.error?.message ?? target?.data.catalog_error ?? null,
    conflict: result.error instanceof ModelConfigurationConflict ? result.error.code : null, loading,
    current: () => !editor || !target?.expires || performance.now() < target.expires,
    cancel: () => setResult((value) => ({ ...value, error: new Error("Model check cancelled.") })),
    retry: () => setRetry((previous) => ({ key: selection, version: (previous?.version ?? 0) + 1 })),
  };
}
