import { useEffect, useEffectEvent, useRef, useState } from "react";
import type { SessionUpdate } from "../api";
import { accountFetch } from "../lib/accountFetch";
import { signInLabel } from "../lib/modelCredentials";
import { readConversationHandoff, type ConversationHandoffDraft, type ConversationHandoffSelection } from "../lib/conversationHandoff";
import { loadSessionSnapshots } from "../lib/hydrateSession";
import { selectSession } from "../lib/selectSession";
import { withAgentRequest } from "../lib/refreshAgents";
import { ArchiveDeadline } from "../lib/sessionArchive";
import { sessions as sessionList, type SessionObservation } from "../lib/sessionList";
import { backendLabel, hostNativeSignIn, useBackendCatalog, usesHostNativeSignIn } from "../hooks/useBackendCatalog";
import { codexDefaultReasoningEffort, confirmedControls, effortSupport, modelOption, useModelSettings, type RuntimeModelDefault } from "../hooks/useModelSettings";
import { useSessionStore, type Agent, type BackendKind, type SessionInfo } from "../stores/sessionStore";
import { BackendCatalogStatus } from "./BackendCatalogStatus";
import { ModelLookupStatus, ModelSelect } from "./ModelSelect";
import { ReasoningEffortSelect } from "./ReasoningEffortSelect";
import { ServiceTierSelect } from "./ServiceTierSelect";
import { Button } from "./ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from "./ui/dialog";
import { Label } from "./ui/label";

interface ModelPickerProps {
  session: SessionInfo;
  open: boolean;
  createInSameDirectory?: boolean;
  handoffSelection?: ConversationHandoffSelection;
  onOpenChange: (open: boolean) => void;
  onApplied?: (session: SessionInfo) => void;
  onModelDefault?: (observed: RuntimeModelDefault) => void;
  onAntigravityCatalog?: () => void;
}

type Draft = Pick<SessionInfo, "model" | "credential_id" | "reasoning_effort" | "service_tier">;
type DraftField = keyof Draft;
type EngineEdits = Partial<Record<BackendKind, Partial<Draft & Pick<SessionInfo, "defaults_source">>>>;
const blankDraft = { model: null, credential_id: null, reasoning_effort: null, service_tier: null };
const fieldLabels = {
  model: "Model", credential_id: "Sign-in", reasoning_effort: "Reasoning effort", service_tier: "Speed",
} satisfies Record<DraftField, string>;
const fields = Object.keys(fieldLabels) as DraftField[];

export function ModelPickerDialog(props: ModelPickerProps) {
  const account = useSessionStore((state) => state.accountGeneration);
  return props.open
    ? <SessionModelPickerDialog key={JSON.stringify([account, props.session.id, props.createInSameDirectory])} {...props} />
    : null;
}

function SessionModelPickerDialog({ session, open, createInSameDirectory, handoffSelection, onOpenChange, onApplied, onModelDefault,
  onAntigravityCatalog }: ModelPickerProps) {
  const token = useSessionStore((state) => state.token);
  const agent = useSessionStore((state) => state.agents.find((item) => item.id === session.agent_id));
  const credentials = useSessionStore((state) => state.credentials);
  const engines = useBackendCatalog();
  const [initial, setInitial] = useState(session);
  const [backend, setBackend] = useState(initial.backend ?? "claude-code");
  const [edits, setEdits] = useState<EngineEdits>({});
  const [clearChoices, setClearChoices] = useState<{ backend: BackendKind; fields: DraftField[] }>();
  const [engineEdited, setEngineEdited] = useState(false);
  const [conflict, setConflict] = useState<"unknown" | "reload" | "review" | null>(null);
  const [started, setStarted] = useState(false);
  const [progress, setProgress] = useState<string | null>(null);
  const busy = progress !== null;
  const [creationNotice, setCreationNotice] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [handoffDraft, setHandoffDraft] = useState<ConversationHandoffDraft>();
  const [handoffLoading, setHandoffLoading] = useState(false);
  const handoffRead = useRef<AbortController | null>(null);
  const write = useRef(false);
  const foreground = useRef(false);
  const focusBeforeOpen = useRef(document.activeElement);
  const dismiss = useEffectEvent(() => onOpenChange(false));
  useEffect(() => {
    foreground.current = true;
    const start = useSessionStore.getState();
    const unsubscribe = useSessionStore.subscribe((state) => {
      if (foreground.current && (state.mainView !== start.mainView || state.activeSessionId !== start.activeSessionId)) {
        foreground.current = false;
        dismiss();
      }
    });
    return () => { foreground.current = false; handoffRead.current?.abort(); unsubscribe(); };
  }, []);

  const prepareHandoff = async () => {
    handoffRead.current?.abort();
    const read = new AbortController();
    handoffRead.current = read;
    setHandoffDraft(undefined);
    setHandoffLoading(true);
    setError(null);
    try {
      const prepared = await readConversationHandoff(session.id, session.working_dir, read.signal, handoffSelection);
      if (foreground.current && handoffRead.current === read) setHandoffDraft(prepared);
    } catch (cause) {
      if (foreground.current && handoffRead.current === read) {
        setError(cause instanceof Error ? cause.message : "Could not prepare the handoff draft.");
      }
    } finally {
      if (foreground.current && handoffRead.current === read) setHandoffLoading(false);
    }
  };

  const initialBackend = initial.backend ?? "claude-code";
  const switching = backend !== initialBackend;
  const engineEdits = edits[backend] ?? {};
  const draft: Draft = { ...(switching ? blankDraft : initial), ...engineEdits };
  const unresolved = clearChoices?.backend === backend ? clearChoices.fields : [];
  const antigravity = backend === "antigravity-cli";
  const sourceEdit = antigravity ? engineEdits.defaults_source : undefined;
  const useAgentDefaults = sourceEdit ? sourceEdit === "agent"
    : switching ? agent?.backend === backend : initial.defaults_source !== "backend";
  const defaults = useAgentDefaults ? agent : undefined;
  const defaultsKnown = !useAgentDefaults || !session.agent_id || !!agent;
  const enginesCatalog = engines.status === "ready" ? engines.catalog : undefined;
  const hostNative = usesHostNativeSignIn(backend, enginesCatalog);
  const catalogCredential = antigravity ? null : draft.credential_id || defaults?.credential_id;
  const startNew = createInSameDirectory || (switching && (started || initial.has_inputs || session.has_inputs
    || (session.message_count ?? 0) > 0 || Boolean(session.claude_session_id) || session.status === "running"));
  const saveEngine = switching || engineEdited;
  const fieldsToSave = fields.filter((field) => createInSameDirectory || switching || field in engineEdits);
  const sourceToSave = sourceEdit || (createInSameDirectory && !switching ? initial.defaults_source : undefined);
  const changes: SessionUpdate = {
    ...Object.fromEntries(fieldsToSave.map((field) => [field, draft[field] ?? null])),
    ...(sourceToSave ? { defaults_source: sourceToSave } : {}),
    ...(saveEngine ? { backend } : {}),
  };
  const precondition = { expected_backend: initialBackend, expected_configuration_version: initial.configuration_version };
  const hasChanges = fieldsToSave.length > 0 || saveEngine || !!sourceEdit;
  const { catalog: readCatalog, menu, error: catalogError, conflict: previewConflict, loading, retry, current, cancel } = useModelSettings(
    backend, catalogCredential, defaultsKnown, [switching ? null : initial.model, defaults?.model],
    antigravity ? { sessionId: session.id, cwd: session.working_dir,
      agentRevision: JSON.stringify([agent?.updated_at, session.configuration_version, session.defaults_source, session.backend]),
      preview: { mode: startNew ? "create" : "update", settings: { ...changes, ...precondition } } } : undefined,
  );
  const resolved = readCatalog?.effective_configuration;
  const effectiveCredential = antigravity
    ? resolved ? resolved.credential_id.value : draft.credential_id
    : catalogCredential;
  const model = resolved ? resolved.model.value : draft.model || defaults?.model || null;
  if (previewConflict === "conversation_started" && !started) setStarted(true);
  const needsReload = conflict === "reload" || previewConflict === "configuration_version_conflict" || previewConflict === "engine_changed";
  const catalog = catalogError && !antigravity ? null : readCatalog;
  const allowClear = antigravity || !!catalogError;
  const knowsModelDefault = !!readCatalog && (!catalogError || !!readCatalog.default_model);
  const runtimeDefaultName = readCatalog?.default_model ? modelOption(readCatalog)?.name ?? readCatalog.default_model : null;
  const selectedModel = modelOption(catalog, model);
  const effortLabels = selectedModel?.reasoning_effort_labels;
  const defaultEffort = backend === "codex" ? codexDefaultReasoningEffort(readCatalog, selectedModel)
    : antigravity ? selectedModel?.default_reasoning_effort ?? (model ? null : readCatalog?.default_reasoning_effort)
    : selectedModel?.default_reasoning_effort || readCatalog?.default_reasoning_effort;
  const effortPending = effortSupport(catalog, model) === "unknown";
  const savedCredential = session.credential_id || (session.defaults_source !== "backend" ? agent?.credential_id : null);
  const reportModelDefault = useEffectEvent((observed: RuntimeModelDefault) => onModelDefault?.(observed));
  useEffect(() => {
    // A draft for a different engine or login cannot update the saved header.
    if (!antigravity && knowsModelDefault && backend === (session.backend ?? "claude-code") &&
      (effectiveCredential || null) === (savedCredential || null)) {
      reportModelDefault({ backend, credential: effectiveCredential || null, name: runtimeDefaultName });
    }
  }, [antigravity, backend, effectiveCredential, knowsModelDefault, runtimeDefaultName, savedCredential, session.backend]);
  const refreshSavedPreview = useEffectEvent(() => onAntigravityCatalog?.());
  useEffect(() => {
    if (antigravity && session.backend === backend
        && (readCatalog?.models_verified === true || readCatalog?.selected_model_verified === false)) refreshSavedPreview();
  }, [antigravity, backend, readCatalog, session.backend]);
  const usableCredentials = credentials.filter((item) => item.backend === backend);
  const effectiveSignIn = usableCredentials.find((item) => item.id === effectiveCredential);
  const signInProblem = Boolean(effectiveCredential && (effectiveSignIn?.needs_reconnect ||
    (!effectiveSignIn && (credentials.some((item) => item.id === effectiveCredential) || !!catalogError))));
  const [showSignIn, setShowSignIn] = useState(false);
  const efforts = selectedModel?.reasoning_efforts ?? catalog?.reasoning_efforts;
  const tiers = selectedModel?.service_tiers ?? catalog?.service_tiers;
  const defaultModel = antigravity && resolved && !draft.model ? resolved.model.value : defaults?.model || readCatalog?.default_model;
  const defaultModelName = modelOption(menu, defaultModel)?.name ?? defaultModel;
  const modelUnconfirmed = Boolean(draft.model && (switching || draft.model !== initial.model) &&
    (catalog?.models_verified === false || catalog?.selected_model_verified === false
      || !catalog || !menu?.models?.some((item) => item.id === draft.model)));
  const requiresModelVerification = resolved
    ? Boolean([resolved.model, resolved.reasoning_effort].some(({ value, source }) => value && source !== "host"))
    : !!(draft.model || defaults?.model || draft.reasoning_effort || defaults?.reasoning_effort);
  const previewBlocksSave = antigravity && ((!defaultsKnown || (sourceEdit === "agent" && (loading || !!catalogError)))
    || (requiresModelVerification && !confirmedControls(catalog, model, draft.reasoning_effort || resolved?.reasoning_effort.value))
    || (!!resolved?.issue && (requiresModelVerification || ["service_tier", "credential_id"].includes(resolved.issue.field))));
  const canApply = hasChanges && !modelUnconfirmed && !previewBlocksSave && unresolved.length === 0;
  const setDraft = <K extends keyof Draft>(field: K, value: Draft[K]) => {
    setEdits((current) => ({ ...current, [backend]: { ...current[backend], [field]: value } }));
    if (unresolved.includes(field)) {
      setClearChoices({ backend, fields: unresolved.filter((pending) => pending !== field) });
    }
    setError(null);
  };
  const inherited = (value?: string | null) => {
    const source = useAgentDefaults ? "Agent default" : "Engine default";
    return defaultsKnown && value ? `${source} (${value})` : source;
  };
  const inheritedModel = antigravity && (resolved && !draft.model ? resolved.model.source === "host" : !defaults?.model) && defaultModelName
    ? `Engine default (${defaultModelName})` : inherited(defaultModelName);
  const inheritedEffortValue = antigravity && resolved && !draft.reasoning_effort ? resolved.reasoning_effort.value
    : defaults?.reasoning_effort || defaultEffort;
  const inheritedEffortLabel = inheritedEffortValue && (effortLabels?.[inheritedEffortValue] ?? inheritedEffortValue);
  const inheritedEffort = antigravity && (resolved && !draft.reasoning_effort ? resolved.reasoning_effort.source === "host"
    : !defaults?.reasoning_effort) && inheritedEffortLabel
    ? `Engine default (${inheritedEffortLabel})` : inherited(inheritedEffortLabel);
  const pendingDefaultEffort = !resolved || draft.reasoning_effort ? defaults?.reasoning_effort : null;
  const inheritedTier = antigravity ? resolved?.service_tier.value : defaults?.service_tier;
  const inheritedSpeed = inherited(inheritedTier === "fast" ? "Fast" : "Normal");
  const incompatibleSpeed = Boolean(!antigravity && inheritedTier && tiers && !tiers.includes(inheritedTier));
  const knownEngines = enginesCatalog?.supported.filter((kind) =>
    enginesCatalog.available.includes(kind) || usesHostNativeSignIn(kind, enginesCatalog)) ?? [];
  const options = ([...new Set([initialBackend, ...knownEngines])] as BackendKind[]).sort();

  const refreshConflict = async (observation: SessionObservation, deadline: ArchiveDeadline) => {
    setProgress("Reading current settings…");
    const current = await deadline.wait((async () => {
      const reply = await accountFetch(`/api/sessions/${encodeURIComponent(session.id)}/info`, {
        headers: { Authorization: `Bearer ${token}` }, cache: "no-store", signal: deadline.signal,
      });
      if (!reply.ok) throw new Error(`Could not read current settings (HTTP ${reply.status}).`);
      return await reply.json() as SessionInfo;
    })());
    if (!foreground.current || !sessionList.current(observation)) return;
    if (current?.id !== session.id || current.archived || !current.backend ||
      !Number.isSafeInteger(current.configuration_version) || current.configuration_version < initial.configuration_version) {
      throw new Error("Could not read the current conversation settings.");
    }
    const savedBackend = current.backend;
    const target = engineEdited ? backend : savedBackend;
    if (current.agent_id && (target === "antigravity-cli" || savedBackend === "antigravity-cli")
      && (current.defaults_source !== "backend" || target !== savedBackend || edits["antigravity-cli"]?.defaults_source === "agent")) {
      const agentId = current.agent_id;
      await withAgentRequest(async (request) => {
        const latest = await deadline.wait((async () => {
          const reply = await accountFetch(`/api/agents/${encodeURIComponent(agentId)}`, {
            headers: { Authorization: `Bearer ${token}` }, cache: "no-store", signal: deadline.signal,
          });
          if (!reply.ok) throw new Error(`Could not read current Agent defaults (HTTP ${reply.status}).`);
          return await reply.json() as Agent;
        })());
        if (!foreground.current || !sessionList.current(observation)) return;
        if (latest?.id !== agentId) throw new Error("Could not read current Agent defaults.");
        useSessionStore.getState().applyAgentObservation(latest, request);
      });
      if (!foreground.current || !sessionList.current(observation)) return;
    }
    if (target !== backend) {
      // Only explicit clears transfer across engines. When an earlier value
      // for the new engine competes with a clear, ask which edit to apply.
      const carried: Partial<Draft> = {};
      const competing: DraftField[] = [];
      for (const field of fields) {
        if (engineEdits[field] !== null) continue;
        if (edits[target]?.[field] != null) competing.push(field);
        else carried[field] = null;
      }
      setEdits((previous) => ({ ...previous, [target]: { ...previous[target], ...carried } }));
      setClearChoices({ backend: target, fields: competing });
    }
    setInitial(current);
    setBackend(target);
    if (target === "antigravity-cli") retry();
    setConflict("review");
  };

  const apply = async (checkOnly = false) => {
    let reloading = checkOnly || needsReload;
    if (!foreground.current || write.current || handoffLoading) return;
    if (!reloading && (creationNotice || !canApply)) return;
    if (!reloading && antigravity && requiresModelVerification && !current()) return;
    const observation = sessionList.capture();
    const deadline = new ArchiveDeadline();
    write.current = true;
    setProgress(startNew ? "Creating conversation…" : "Saving settings…");
    setError(null);
    let created: SessionInfo | null = null;
    try {
      if (reloading) {
        await refreshConflict(observation, deadline);
        return;
      }
      const updated = await deadline.wait((async () => {
        const url = startNew ? `/api/agents/${encodeURIComponent(session.agent_id ?? "")}/sessions` : `/api/sessions/${encodeURIComponent(session.id)}`;
        const res = await accountFetch(url, {
          method: startNew ? "POST" : "PATCH",
          signal: deadline.signal,
          headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}` },
          body: JSON.stringify(startNew ? { ...changes, backend, working_dir: session.working_dir,
            ...(handoffDraft ? { handoff_source: handoffDraft.source } : {}) }
            : { ...changes, ...precondition }),
        });
        if (!res.ok) {
          if (res.status >= 500 || res.status === 408) {
            if (startNew) throw new Error("Creation could not be confirmed.");
            throw new Error(`Could not confirm the save (HTTP ${res.status}).`);
          }
          const detail = (await res.json().catch(() => ({}))).detail;
          return { ok: false as const, detail, status: res.status };
        }
        const row = await res.json() as SessionInfo;
        if (!row?.id || (!startNew && row.id !== session.id) || !Number.isSafeInteger(row.configuration_version)) {
          throw new Error("Invalid conversation response.");
        }
        return { ok: true as const, row };
      })());
      if (!updated) throw new Error("Saving conversation settings could not be confirmed.");
      if (!sessionList.accountCurrent(observation)) return;
      if (!updated.ok) {
        if (!foreground.current || !sessionList.current(observation)) return;
        const { detail } = updated;
        const message = typeof detail === "string" ? detail : detail?.message ?? `Could not save settings (HTTP ${updated.status}).`;
        if (detail?.code === "conversation_started") setStarted(true);
        if (updated.status === 409 && (detail?.code === "configuration_version_conflict" || detail?.code === "engine_changed")) {
          reloading = true;
          setConflict("reload");
          await refreshConflict(observation, deadline);
          return;
        }
        setError(message);
        return;
      }
      deadline.finish();
      if (startNew) {
        created = updated.row;
        const confirmation = new ArchiveDeadline();
        let accepted: boolean;
        try {
          accepted = await sessionList.created(created, observation, { deadline: confirmation });
        } finally { confirmation.finish(); }
        if (!foreground.current || !sessionList.accountCurrent(observation)) return;
        if (!accepted || !sessionList.current(observation)) {
          setCreationNotice("The new conversation was saved. Open it from the session list.");
          return;
        }
        if (!antigravity && knowsModelDefault) onModelDefault?.({
          backend, credential: effectiveCredential || null, name: runtimeDefaultName,
        });
        onOpenChange(false);
        void selectSession(created.id, created.agent_id, { fresh: true });
        return;
      }
      const row = updated.row;
      sessionList.settingsSaved(row, observation);
      if (!foreground.current || !sessionList.current(observation)) return;
      if (!antigravity && knowsModelDefault) onModelDefault?.({
        backend, credential: effectiveCredential || null, name: runtimeDefaultName,
      });
      onApplied?.(row);
      onOpenChange(false);
    } catch (cause) {
      if (!reloading && startNew && sessionList.accountCurrent(observation)) void sessionList.refresh();
      if (!foreground.current || !sessionList.accountCurrent(observation)) return;
      if (reloading) {
        if (sessionList.current(observation)) setError(cause instanceof Error ? cause.message : "Could not read current settings.");
      } else if (startNew) {
        setCreationNotice(created ? "The new conversation was saved. Check the session list."
          : "Creation could not be confirmed. Check the session list before creating another conversation.");
      } else if (sessionList.current(observation)) {
        void loadSessionSnapshots(session.id, { fresh: true }).catch(() => {});
        setConflict("unknown");
        setError(cause instanceof Error ? cause.message : "Could not change conversation settings.");
      }
    } finally {
      deadline.finish();
      write.current = false;
      if (foreground.current) setProgress(null);
    }
  };

  const canEdit = !busy && !creationNotice && !needsReload;
  const savedDefault = initial.defaults_source === "backend" ? "Engine default" : "Agent default";
  const savedAntigravity = initialBackend === "antigravity-cli";
  const savedCatalog = useModelSettings(initialBackend, null, conflict === "review" && savedAntigravity, [],
    savedAntigravity ? {
      sessionId: initial.id, agentRevision: agent?.updated_at,
      preview: { mode: "saved", settings: precondition },
    } : undefined);
  const displayValue = (field: DraftField, value: Draft[DraftField], empty: string) => {
    if (!value) return empty;
    if (field === "service_tier") return value === "fast" ? "Fast" : "Normal";
    if (field === "credential_id") return signInLabel(credentials, value);
    return value;
  };
  const displaySaved = (field: DraftField) => {
    if (savedAntigravity) {
      const effective = savedCatalog.catalog?.effective_configuration?.[field];
      if (!effective) return displayValue(field, initial[field], savedCatalog.loading ? "Checking…" : "Unavailable");
      if (effective.source === "session") return displayValue(field, effective.value, "Unavailable");
      const source = effective.source === "agent" ? "Agent default" : "Host defaults";
      if (effective.value) return `${source} (${displayValue(field, effective.value, source)})`;
      if (field === "credential_id" && effective.source === "host") return "Host sign-in";
      if (field === "service_tier" && effective.source === "host") return "Unsupported";
      return source;
    }
    if (initial[field]) return displayValue(field, initial[field], savedDefault);
    if (initial.defaults_source !== "backend" && agent?.[field]) {
      return `${savedDefault} (${displayValue(field, agent[field], savedDefault)})`;
    }
    return savedDefault;
  };
  const readyFields = fieldsToSave.filter((field) => !unresolved.includes(field));
  const retainedDrafts = Object.entries(edits).flatMap(([engine, values]) => {
    if (engine === backend) return [];
    const pending = fields.filter((field) => (
      field in values && (values[field] !== null || (engineEdits[field] !== null && !unresolved.includes(field)))
    ));
    return pending.length || values.defaults_source ? [{ engine, values, pending }] : [];
  });
  return (
    <Dialog open={open} onOpenChange={(next) => {
      if (!next && write.current) return;
      if (!next) foreground.current = false;
      onOpenChange(next);
    }}>
      <DialogContent className="model-picker-dialog flex w-[calc(100%_-_1.5rem)] max-w-md flex-col overflow-hidden"
        onCloseAutoFocus={(event) => {
          if (focusBeforeOpen.current instanceof HTMLElement && focusBeforeOpen.current.isConnected) {
            event.preventDefault();
            focusBeforeOpen.current.focus();
          }
        }}>
        <DialogHeader>
          <DialogTitle>{createInSameDirectory ? "New chat in this directory" : "Conversation settings"}</DialogTitle>
          <DialogDescription>{createInSameDirectory ? session.working_dir : startNew
            ? "Starts a new conversation. You can still return to this one."
            : switching ? "Changes the engine of this empty conversation." : "Changes apply from the next turn."}
          </DialogDescription>
        </DialogHeader>
        <form className="flex min-h-0 flex-col gap-3" onSubmit={(event) => { event.preventDefault(); void apply(); }}>
          <fieldset disabled={!canEdit} className="min-h-0 space-y-4 overflow-y-auto p-1">
            {createInSameDirectory && <section className="space-y-2">
              <Button type="button" size="sm" variant="outline" disabled={handoffLoading}
                onClick={() => void prepareHandoff()}>
                {handoffLoading ? "Reading original conversation…" : handoffDraft ? "Refresh handoff draft" : "Prepare handoff draft"}
              </Button>
              {handoffDraft && <details>
                <summary>Review handoff draft</summary>
                <pre className="max-h-40 overflow-auto whitespace-pre-wrap break-words text-xs">{handoffDraft.prompt}</pre>
              </details>}
            </section>}
            {conflict === "review" && <section className="space-y-1 rounded-lg border border-border p-3 text-sm">
              <p className="font-medium">Current saved settings</p>
              <dl className="grid grid-cols-[max-content_1fr] gap-x-3">
                <dt>Engine</dt><dd>{backendLabel(initialBackend)}</dd>
                <dt>Defaults</dt><dd>{savedDefault}</dd>
                {fields.map((field) => <div className="contents" key={field}>
                  <dt>{fieldLabels[field]}</dt><dd>{displaySaved(field)}</dd>
                </div>)}
              </dl>
              {!creationNotice && <p role="status">Review your changes before applying them.</p>}
            </section>}
            {conflict === "review" && (saveEngine || sourceEdit || readyFields.length > 0) && (
              <section aria-label="Changes to apply" className="space-y-1 rounded-lg border border-border p-3 text-sm">
                <p className="font-medium">Changes to apply</p>
                <dl className="grid grid-cols-[max-content_1fr] gap-x-3">
                  {saveEngine && <><dt>Engine</dt><dd>{backendLabel(backend)}</dd></>}
                  {sourceEdit && <><dt>Defaults</dt><dd>{sourceEdit === "agent" ? "Agent default" : "Host defaults"}</dd></>}
                  {readyFields.map((field) => <div className="contents" key={field}>
                    <dt>{fieldLabels[field]}</dt><dd>{displayValue(field, draft[field], "Use default")}</dd>
                  </div>)}
                </dl>
              </section>
            )}
            {conflict === "review" && retainedDrafts.map(({ engine, values, pending }) => {
              const label = backendLabel(engine);
              const title = `Unapplied edits for ${label}`;
              const canSwitch = options.some((option) => option === engine) && (engine === initialBackend || !!agent);
              return <section aria-label={title} className="space-y-1 rounded-lg border border-border p-3 text-sm" key={engine}>
                <p className="font-medium">{title}</p>
                <dl className="grid grid-cols-[max-content_1fr] gap-x-3">
                  {values.defaults_source && <><dt>Defaults</dt><dd>{values.defaults_source === "agent" ? "Agent default" : "Host defaults"}</dd></>}
                  {pending.map((field) => <div className="contents" key={field}>
                    <dt>{fieldLabels[field]}</dt><dd>{displayValue(field, values[field] ?? null, "Use default")}</dd>
                  </div>)}
                </dl>
                {!creationNotice && <p>{canSwitch ? `Select ${label} to continue editing this draft.` : `${label} is currently unavailable for switching.`}
                  {" Applying the current changes discards these edits."}</p>}
              </section>;
            })}
            {conflict === "review" && unresolved.map((field) => (
              <fieldset className="space-y-2 rounded-lg border border-border p-3 text-sm" key={field}>
                <legend className="font-medium">Choose a value for {fieldLabels[field].toLowerCase()}</legend>
                <div className="flex flex-wrap gap-2">
                  <Button type="button" size="sm" variant="outline" onClick={() => setDraft(field, null)}>
                    Clear {fieldLabels[field].toLowerCase()} override
                  </Button>
                  <Button type="button" size="sm" variant="outline" onClick={() => setDraft(field, draft[field])}>
                    Use earlier {fieldLabels[field].toLowerCase()} choice ({displayValue(field, draft[field], "Use default")})
                  </Button>
                </div>
              </fieldset>
            ))}
            <fieldset className="space-y-2">
              <legend className="text-sm font-medium">Engine</legend>
              <div className="grid grid-cols-2 gap-2 sm:grid-cols-3">
                {options.map((item) => <label key={item} className="min-w-0">
                  <input type="radio" name="conversation-engine" value={item} checked={backend === item}
                    disabled={item !== initialBackend && !agent} className="peer sr-only"
                    onChange={() => { setBackend(item); setEngineEdited(true); setError(null); }} />
                  <span className="block cursor-pointer rounded-lg border border-border px-3 py-2 text-center text-sm peer-checked:border-primary peer-checked:bg-accent peer-focus-visible:ring-2 peer-focus-visible:ring-ring peer-disabled:opacity-50">
                    {backendLabel(item, enginesCatalog)}
                    {enginesCatalog && !enginesCatalog.available.includes(item) && usesHostNativeSignIn(item, enginesCatalog)
                      && <span className="block text-xs text-muted-foreground">CLI not detected</span>}
                  </span>
                </label>)}
              </div>
              <BackendCatalogStatus read={engines} />
            </fieldset>
            {antigravity && agent && <div className="space-y-2">
              <Label htmlFor="session-defaults-source">Configuration defaults</Label>
              <select id="session-defaults-source" value={useAgentDefaults ? "agent" : "backend"}
                className="h-9 w-full rounded-lg border border-border bg-card px-3 text-sm"
                onChange={(event) => {
                  const defaults_source = event.target.value === "agent" ? "agent" : "backend";
                  setEdits((current) => ({ ...current, [backend]: { ...current[backend], defaults_source } }));
                  setError(null);
                }}>
                <option value="agent">Agent defaults</option>
                <option value="backend">Host defaults</option>
              </select>
            </div>}
            <ModelSelect id="session-model" value={draft.model ?? ""} catalog={antigravity ? menu : catalog} allowClear={allowClear}
              inherited={inheritedModel} onChange={(value) => setDraft("model", value || null)} />
            {modelUnconfirmed && catalog && !loading && <p className="text-xs text-destructive">
              {catalog.models_verified === false || catalog.selected_model_verified === false
                ? "Model verification is pending." : "Choose a model from the current catalog."}
            </p>}
            {(draft.reasoning_effort || defaults?.reasoning_effort || efforts?.length || effortPending) ? (
              <ReasoningEffortSelect id="session-reasoning-effort" value={draft.reasoning_effort ?? ""}
                onChange={(value) => setDraft("reasoning_effort", value || null)} model={model} catalog={catalog} allowClear={allowClear}
                inherited={pendingDefaultEffort && effortPending ? `${inheritedEffort} — verification pending`
                  : pendingDefaultEffort && efforts && !efforts.includes(pendingDefaultEffort)
                    ? `${inheritedEffort} — unavailable for this model` : inheritedEffort} />
            ) : null}
            {(draft.service_tier || inheritedTier === "fast" || incompatibleSpeed || tiers?.includes("fast")) && (
              <ServiceTierSelect id="session-service-tier" value={draft.service_tier ?? ""}
                onChange={(value) => setDraft("service_tier", value === "fast" || value === "default" ? value : null)}
                model={model} catalog={catalog} allowClear={allowClear}
                inherited={incompatibleSpeed ? `${inheritedSpeed} — unavailable for this model` : inheritedSpeed} />
            )}
            {incompatibleSpeed && !draft.service_tier && !tiers?.length &&
              <p className="text-xs text-destructive">In Agent settings, expand Model defaults and set Speed to Normal (default).</p>}
            {!defaultsKnown && <p className="text-xs text-muted-foreground">Agent defaults are unavailable.</p>}
            {loading && <ModelLookupStatus cancel={cancel} hasNames={!!menu?.models?.length}
              source={!antigravity ? undefined : draft.model ? "Session override"
                : defaults?.model ? "Agent default" : "Checking default source"} />}
            {catalogError && <div className="flex flex-wrap items-center gap-2 text-xs text-destructive">
              {!resolved?.issue && <p role="alert">{catalogError}</p>}
              {!previewConflict && <Button type="button" size="sm" variant="outline" onClick={retry}>Retry catalog</Button>}
            </div>}
            {resolved?.issue && <p role="alert" className="text-xs text-destructive">{resolved.issue.message}</p>}
            {antigravity && effectiveCredential && <Button type="button" size="sm" variant="outline"
              onClick={() => setDraft("credential_id", null)}>Use host sign-in</Button>}
            {hostNative ? <p className="text-xs text-muted-foreground">{hostNativeSignIn}</p> :
            <details open={showSignIn || signInProblem} onToggle={(event) => setShowSignIn(event.currentTarget.open)} className="border-t border-border pt-3">
              <summary className="cursor-pointer text-sm font-medium">Sign-in</summary>
              <div className="mt-3 space-y-2">
                <Label htmlFor="session-credential">Sign-in for this conversation</Label>
                <select id="session-credential" value={draft.credential_id ?? ""} className="h-9 w-full rounded-lg border border-border bg-card px-3 text-sm"
                  onChange={(event) => setDraft("credential_id", event.target.value || null)}>
                  <option value="">{useAgentDefaults ? inherited(defaults?.credential_id
                    ? signInLabel(credentials, defaults.credential_id, "selected credential")
                    : "host sign-in") : "Host default sign-in"}</option>
                  {draft.credential_id && !usableCredentials.some((item) => item.id === draft.credential_id) &&
                    <option value={draft.credential_id}>Selected sign-in (unavailable)</option>}
                  {usableCredentials.map((item) => <option key={item.id} value={item.id}>
                    {signInLabel(credentials, item.id)} · {item.auth_type === "oauth" ? "OAuth" : "API key"}{item.needs_reconnect ? " · reconnect required" : ""}
                  </option>)}
                </select>
                {signInProblem && <p className="text-xs text-destructive">Choose a compatible sign-in.</p>}
              </div>
            </details>}
          </fieldset>
          {creationNotice && <p role="alert" className="model-error text-xs text-destructive">{creationNotice}</p>}
          {error && <p role="alert" className="model-error text-xs text-destructive">{error}</p>}
          {conflict === "unknown" && <div className="flex flex-wrap items-center gap-2 text-sm">
            <span>Save result unknown. Your draft is still here.</span>
            <Button type="button" size="sm" variant="outline" disabled={busy}
              onClick={() => void apply(true)}>Check saved values</Button>
          </div>}
          {busy && <p role="status" className="text-xs text-muted-foreground">{progress}</p>}
          <div className="flex shrink-0 justify-end gap-2 border-t border-border pt-3">
            <Button type="button" variant="outline" disabled={busy} onClick={() => onOpenChange(false)}>Cancel</Button>
            <Button type="submit" className="btn-apply-model-settings"
              disabled={needsReload ? busy : !canEdit || !canApply}>
              {needsReload ? "Reload settings" : startNew ? `New session with ${backendLabel(backend)}`
                : conflict === "review" ? "Apply changes" : "Apply"}
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
}
