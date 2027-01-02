import { accountFetch as fetch } from "../lib/accountFetch";
import { useCallback, useEffect, useRef, useState, type SyntheticEvent } from "react";
import { IconArchive, IconPlus, IconTrash, IconUsers } from "@tabler/icons-react";
import { readAgentReceipt, setAgentPinned } from "../api/agents";
import { applyAgentConnector, fetchAgentConnectors, reserveAgentConnector, settleAgentConnector } from "../api/connectors";
import { newSubmissionId } from "../lib/submission";
import { signInLabel } from "../lib/modelCredentials";
import { openAgentChat } from "../lib/openAgentChat";
import { pinnedInOrder } from "../lib/sidebarPins";
import { knownAgentScope, refreshAgents, withAgentRequest } from "../lib/refreshAgents";
import { agentReadStatusIsCurrent, agentRequestIsCurrent } from "../lib/agentUpdates";
import { RequestDeadline } from "../lib/requestDeadline";
import { backendLabel, hostNativeSignIn, useBackendCatalog, usesHostNativeSignIn } from "../hooks/useBackendCatalog";
import { useIsMobileDrawer } from "../lib/layoutBreakpoint";
import { codexDefaultReasoningEffort, confirmedControls, effortSupport, modelOption, useModelSettings } from "../hooks/useModelSettings";
import {
  useSessionStore,
  type Agent,
  type PageTab,
  type SubagentDefinition,
} from "../stores/sessionStore";
import { BackendCatalogStatus } from "./BackendCatalogStatus";
import type { BackendCatalog } from "../api";
import { EmojiPicker } from "./EmojiPicker";
import { ItemLibrary, type LibraryItem } from "./ItemLibrary";
import { ModelLookupStatus, ModelSelect } from "./ModelSelect";
import { PageHeader } from "./PageHeader";
import { ReasoningEffortSelect } from "./ReasoningEffortSelect";
import { ServiceTierSelect } from "./ServiceTierSelect";
import { Button } from "./ui/button";
import { Input } from "./ui/input";
import { Label } from "./ui/label";

const API = `${window.location.origin}/api/agents`;

/** Built-in MCP servers every agent gets unless told otherwise. */
const BUILTIN_MCP = ["ask", "bg", "ask_agent", "schedule"] as const;

type AgentDraft = {
  name: string;
  description: string;
  avatar: string;
  systemPrompt: string;
  credentialId: string;
  model: string;
  reasoningEffort: string;
  serviceTier: string;
  backend: string;
  toolAllow: string;
  toolDeny: string;
  subagents: SubagentDefinition[];
};

type ConnectorBindingRead =
  | { status: "loading" }
  | { status: "ready"; ids: string[] }
  | { status: "failed" };

type EngineDraft = Pick<AgentDraft, "credentialId" | "model" | "reasoningEffort" | "serviceTier">;
const blankEngine: EngineDraft = { credentialId: "", model: "", reasoningEffort: "", serviceTier: "" };

type ConnectorBindingEdit =
  | { status: "preparing" | "writing"; enabled: boolean }
  | { status: "unknown" | "checking"; operationId: string; checkFailed?: boolean }
  | { status: "settling" | "unsettled"; operationId: string }
  | { status: "not_sent"; intentId?: string }
  | { status: "rejected" | "applied" | "retired" | "unavailable" };

const bindingStatusText: Record<ConnectorBindingEdit["status"], string> = {
  preparing: "Preparing update…",
  writing: "Saving update…",
  unknown: "Update unconfirmed.",
  checking: "Checking update…",
  settling: "Closing unused reservation…",
  unsettled: "Update not sent. Could not confirm that the reservation closed.",
  not_sent: "Update was not sent. Try again.",
  rejected: "Update was rejected.",
  applied: "Previous update confirmed.",
  retired: "Previous update can no longer apply.",
  unavailable: "Previous result unavailable. A delayed update cannot apply.",
};

function bindingEditBlocked(edit?: ConnectorBindingEdit): boolean {
  return edit?.status === "preparing" || edit?.status === "writing"
    || edit?.status === "unknown" || edit?.status === "checking"
    || edit?.status === "settling" || edit?.status === "unsettled";
}

function agentFields(draft: AgentDraft) {
  return {
    name: draft.name.trim(),
    description: draft.description.trim(),
    avatar: draft.avatar.trim() || null,
    system_prompt: draft.systemPrompt,
    credential_id: draft.credentialId || null,
    model: draft.model.trim() || null,
    reasoning_effort: draft.reasoningEffort || null,
    service_tier: draft.backend === "codex" ? draft.serviceTier || null : null,
    backend: draft.backend,
    tool_allow: draft.toolAllow,
    tool_deny: draft.toolDeny,
    // Unnamed rows are drafts the user never filled in, not definitions.
    subagents: draft.subagents.filter((sa) => sa.name.trim()),
  };
}

type AgentField = keyof ReturnType<typeof agentFields>;
type UnconfirmedSave = {
  name: string;
  fields: AgentField[];
  check: "idle" | "reading" | "failed" | "ready";
};

const fieldLabels: Record<AgentField, string> = {
  name: "Name", description: "One-line role", avatar: "Avatar", system_prompt: "System prompt",
  credential_id: "Sign-in", model: "Model", reasoning_effort: "Reasoning effort", service_tier: "Speed",
  backend: "Engine", tool_allow: "Allowed tools", tool_deny: "Blocked tools", subagents: "Sub-agents",
};

/** The Agents page — "Agents › All", "Agents › New Agent", "Agents › <name>".
 *
 * Two tabs. **All** lists every agent (sidebar-pins.md §6): the ones pinned
 * to the sidebar, the ones that aren't, and the archived — which is where
 * the old Archived tab went. **Create** (or **Edit**, with an agent open) is
 * the form that replaced the two-pane settings dialog, laid out the way the
 * console design lays it out: identity across the top, the system prompt as
 * the wide centrepiece, then engine / connectors / tool policy in a row of
 * equal-weight panels.
 */
export function AgentFormPage({
  onToggleSidebar,
}: {
  onToggleSidebar: () => void;
}) {
  const account = useSessionStore((s) => s.accountGeneration);
  const opening = useSessionStore((s) => s.agentFormGeneration);
  const agentId = useSessionStore((s) => s.editingAgentId);
  return <AgentFormInstance key={JSON.stringify([account, opening, agentId])} onToggleSidebar={onToggleSidebar} />;
}

function AgentFormInstance({
  onToggleSidebar,
}: {
  onToggleSidebar: () => void;
}) {
  const token = useSessionStore((s) => s.token);
  const agents = useSessionStore((s) => s.agents);
  const archived = useSessionStore((s) => s.archivedAgents);
  const archivedRead = useSessionStore((s) => s.archivedAgentsRead);
  const upsertAgent = useSessionStore((s) => s.upsertAgent);
  const editingAgentId = useSessionStore((s) => s.editingAgentId);
  const credentials = useSessionStore((s) => s.credentials);
  const installations = useSessionStore((s) => s.connectorInstallations);
  const backendRead = useBackendCatalog();
  const engineCatalog = backendRead.status === "ready" ? backendRead.catalog : undefined;
  const showChat = useSessionStore((s) => s.showChat);
  const openAgentForm = useSessionStore((s) => s.openAgentForm);
  const setActiveAgentId = useSessionStore((s) => s.setActiveAgentId);
  const tab = useSessionStore((s) => s.pageTab);
  const setTab = useSessionStore((s) => s.setPageTab);
  const sessions = useSessionStore((s) => s.sessions);
  const isMobileDrawer = useIsMobileDrawer();

  const editing = agents.find((a) => a.id === editingAgentId)
    ?? archived.find((a) => a.id === editingAgentId) ?? null;
  const [opening] = useState(() => {
    const { accountGeneration, agentFormGeneration, editingAgentId } = useSessionStore.getState();
    return { accountGeneration, agentFormGeneration, editingAgentId };
  });
  const mounted = useRef(false);
  const retireChat = useRef<(() => void) | null>(null);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      retireChat.current?.();
    };
  }, []);
  const isCurrent = useCallback(() => {
    const current = useSessionStore.getState();
    return mounted.current && current.accountGeneration === opening.accountGeneration
      && current.agentFormGeneration === opening.agentFormGeneration
      && current.editingAgentId === opening.editingAgentId && current.mainView === "agent-form";
  }, [opening]);

  const [initialDraft] = useState<AgentDraft>(() => ({
    name: editing?.name ?? "",
    description: editing?.description ?? "",
    avatar: editing?.avatar ?? "",
    systemPrompt: editing?.system_prompt ?? "",
    backend: editing?.backend ?? "",
    credentialId: editing?.credential_id ?? "",
    model: editing?.model ?? "",
    reasoningEffort: editing?.reasoning_effort ?? "",
    serviceTier: editing?.service_tier ?? "",
    toolAllow: editing?.tool_allow ?? "",
    toolDeny: editing?.tool_deny ?? "",
    subagents: editing?.subagents ?? [],
  }));
  const [name, setName] = useState(initialDraft.name);
  const [description, setDescription] = useState(initialDraft.description);
  const [avatar, setAvatar] = useState(initialDraft.avatar);
  const [systemPrompt, setSystemPrompt] = useState(initialDraft.systemPrompt);
  const [backendChoice, setBackendChoice] = useState(initialDraft.backend);
  const backend = backendChoice || (editingAgentId ? "" : engineCatalog?.default ?? "");
  const [engines, setEngines] = useState<Record<string, EngineDraft>>({});
  const engine = engines[backend] ?? (backend === initialDraft.backend ? initialDraft : blankEngine);
  const { credentialId, model, reasoningEffort, serviceTier } = engine;
  const editEngine = (patch: Partial<EngineDraft>) => {
    setEngines((prior) => ({ ...prior, [backend]: { ...engine, ...patch } }));
  };
  const antigravity = backend === "antigravity-cli";
  const modelDefaults = useRef<HTMLDetailsElement>(null);
  const { catalog: readCatalog, menu, error: catalogError, loading: loadingCatalog, retry: retryCatalog, current, cancel } = useModelSettings(
    backend, credentialId, tab === "form" && !!backend, [backend === initialDraft.backend ? initialDraft.model : null],
    antigravity ? { model, agentRevision: editing?.updated_at } : undefined,
  );
  const catalog = catalogError && !antigravity ? null : readCatalog;
  const allowClear = antigravity || !!catalogError;
  const requiresConfirmation = antigravity && !!(model || reasoningEffort)
    && (backend !== initialDraft.backend || model !== initialDraft.model || reasoningEffort !== initialDraft.reasoningEffort
      || credentialId !== initialDraft.credentialId || serviceTier !== initialDraft.serviceTier);
  const pendingControls = requiresConfirmation && !confirmedControls(catalog, model, reasoningEffort);
  const [toolAllow, setToolAllow] = useState(initialDraft.toolAllow);
  const [toolDeny, setToolDeny] = useState(initialDraft.toolDeny);
  const toolPolicy = engineCatalog?.tool_policy[backend];
  const [connectorBindings, setConnectorBindings] = useState<ConnectorBindingRead>({ status: "loading" });
  const [connectorEdits, setConnectorEdits] = useState<Record<string, ConnectorBindingEdit | undefined>>({});
  const pendingConnectors = useRef(new Set<string>());
  // Sub-agents this agent brings with it (native-subagents.md §6). Empty is
  // the normal case: the CLI's own built-ins are always available.
  const [subagents, setSubagents] = useState(initialDraft.subagents);
  const [busy, setBusy] = useState(false);
  const [pendingAgentOps, setPendingAgentOps] = useState<ReadonlySet<string>>(() => new Set());
  const pendingAgentOpsRef = useRef(new Set<string>());
  const setAgentOpPending = useCallback((id: string, active: boolean) => {
    if (active) pendingAgentOpsRef.current.add(id);
    else pendingAgentOpsRef.current.delete(id);
    setPendingAgentOps(new Set(pendingAgentOpsRef.current));
  }, []);
  const saving = useRef(false);
  const saveVersion = useRef(0);
  const freezeEdit = (event: SyntheticEvent) => {
    if (saving.current) { event.preventDefault(); event.stopPropagation(); }
  };
  const [error, setError] = useState<string | null>(null);
  const [unconfirmed, setUnconfirmed] = useState<UnconfirmedSave | null>(null);
  const checkSaved = async (save: UnconfirmedSave) => {
    if (!isCurrent() || saving.current) return;
    const reading = { ...save, check: "reading" as const };
    setUnconfirmed(reading);
    try {
      const fresh = await withAgentRequest(async request => {
        await refreshAgents(request);
        return agentRequestIsCurrent(request, useSessionStore.getState()) && agentReadStatusIsCurrent(request);
      }, "all");
      if (isCurrent()) setUnconfirmed(current => current === reading ? { ...save, check: fresh ? "ready" : "failed" } : current);
    } catch {
      if (isCurrent()) setUnconfirmed(current => current === reading ? { ...save, check: "failed" } : current);
    }
  };
  const savedRows = unconfirmed?.check === "ready" ? [...agents, ...archived].filter(row =>
    editingAgentId ? row.id === editingAgentId : row.name === unconfirmed.name) : [];
  // Only this form's own confirmed writes advance the PATCH baseline.
  const patchBase = useRef(agentFields(initialDraft));

  const headers = {
    Authorization: `Bearer ${token}`,
    "Content-Type": "application/json",
  };

  useEffect(() => {
    if (!editingAgentId || connectorBindings.status !== "loading" || !isCurrent()) return;
    const read = new AbortController();
    void fetchAgentConnectors(token, editingAgentId, read.signal).then(
      ({ installation_ids, pending_operations }) => {
        if (read.signal.aborted || !isCurrent()) return;
        setConnectorEdits(Object.fromEntries(Object.entries(pending_operations ?? {}).map(([id, operationId]) => [
          id, { status: "unknown", operationId },
        ])));
        setConnectorBindings({ status: "ready", ids: installation_ids });
      },
      () => {
        if (!read.signal.aborted && isCurrent()) setConnectorBindings({ status: "failed" });
      },
    );
    return () => read.abort();
  }, [token, editingAgentId, isCurrent, connectorBindings.status]);

  useEffect(() => {
    const read = useSessionStore.getState().archivedAgentsRead;
    if (tab === "all" && !read.loading && (!read.loaded || read.invalidated)) {
      void refreshAgents(undefined, "all").catch(() => {});
    }
  }, [tab, token]);

  const save = async () => {
    if (!isCurrent() || useSessionStore.getState().pageTab !== "form" || !name.trim() || !backend || saving.current) return;
    if (pendingControls || (requiresConfirmation && !current())) return;
    if (model && (model !== initialDraft.model || backend !== initialDraft.backend) &&
      (catalog?.models_verified === false || catalog?.selected_model_verified === false
        || !catalog || !menu?.models?.some((item) => item.id === model))) {
      focusModelDefault("agent-model");
      setError(catalog?.models_verified !== false && catalog?.selected_model_verified !== false && catalog
        ? "Choose a model from the current catalog."
        : "Wait for the model catalog or retry its request.");
      return;
    }
    for (const [field, value, supported] of [
      ["tool_allow", toolAllow, toolPolicy?.allow],
      ["tool_deny", toolDeny, toolPolicy?.deny],
    ] as const) {
      if (value.trim() && supported === false) {
        setError(`${backend} cannot enforce ${field}. Clear this policy or select a backend that supports it.`);
        return;
      }
    }
    saving.current = true;
    const version = ++saveVersion.current;
    // A dispatch snapshot can retire the cache request without retiring this draft.
    const ownsFeedback = () => isCurrent() && saveVersion.current === version;
    // Keep the uncertain fields for an explicit retry, but retire its comparison.
    if (unconfirmed) setUnconfirmed({ ...unconfirmed, check: "idle" });
    setBusy(true);
    setError(null);
    const fields = agentFields({
      name, description, avatar, systemPrompt, credentialId, model,
      reasoningEffort, serviceTier, backend, toolAllow, toolDeny, subagents,
    });
    const baseline = patchBase.current;
    const backendChanged = fields.backend !== baseline.backend;
    // The opening owns create/edit identity; list membership can change while
    // its draft remains mounted, including a confirmed archive or deletion.
    const body = editingAgentId
      ? Object.fromEntries(Object.entries(fields).filter(([key, value]) =>
        JSON.stringify(value) !== JSON.stringify(baseline[key as AgentField])
        // A lost acknowledgment can make restoring the previous value a real edit.
        || unconfirmed?.fields.includes(key as AgentField)
        // Changing the engine intentionally resets its associated settings,
        // including values that another client may have changed in the meantime.
        || (backendChanged && ["credential_id", "model", "reasoning_effort", "service_tier"].includes(key))
      ))
      : { ...fields, mcp_servers: [...BUILTIN_MCP] };
    const request = useSessionStore.getState().beginAgentRequest();
    const deadline = new RequestDeadline();
    let repairField: string | undefined;
    let unknown = true;
    try {
      const outcome = await deadline.wait((async () => {
        const res = await fetch(editingAgentId ? `${API}/${encodeURIComponent(editingAgentId)}` : API, {
          method: editingAgentId ? "PATCH" : "POST",
          headers,
          signal: deadline.signal,
          body: JSON.stringify(body),
        });
        if (!res.ok) {
          unknown = res.status >= 500 || res.status === 408;
          if (unknown) throw new Error(`HTTP ${res.status}`);
          const detailBody = await res.json().catch(() => ({}));
          const detail = detailBody?.detail;
          if (detail?.field === "reasoning_effort") repairField = "agent-reasoning-effort";
          if (detail?.field === "service_tier") repairField = "agent-service-tier";
          throw new Error(typeof detail === "string" ? detail : detail?.message ?? `HTTP ${res.status}`);
        }
        return await readAgentReceipt(res, editingAgentId);
      })());
      if (outcome === null) {
        throw new Error(unknown ? "Saving agent timed out after 30 seconds." : "Failed to save agent");
      }
      const saved = outcome;
      unknown = false;
      if (ownsFeedback()) {
        setUnconfirmed(null);
        if (editingAgentId) patchBase.current = fields;
      }
      if (!agentRequestIsCurrent(request, useSessionStore.getState())) return;
      upsertAgent(saved, request);
      const current = useSessionStore.getState();
      if (!agentRequestIsCurrent(request, current) || !ownsFeedback() || current.pageTab !== "form") return;
      const live = current.agents.find(row => row.id === saved.id);
      if (!live) throw new Error("This agent was archived while saving. Your draft has been kept.");
      // The server broadcasts before replying. An equivalent WS row confirms
      // this save, but a different edit winning the merge must not take us away.
      if (live !== saved && (live.updated_at !== saved.updated_at ||
        (Object.keys(fields) as AgentField[]).some(key => JSON.stringify(live[key]) !== JSON.stringify(saved[key])))) return;
      // Select what you just made: the sidebar unfolds it, a new session
      // lands under it, and the account menu's "Agent settings" edits it.
      setActiveAgentId(saved.id);
      showChat();
    } catch (e) {
      if (ownsFeedback()) {
        if (unknown) {
          setUnconfirmed({
            name: fields.name, check: "idle",
            fields: (Object.keys(fields) as AgentField[]).filter(key => key in body),
          });
        } else {
          setError(e instanceof Error ? e.message : "Failed to save agent");
        }
        const field = repairField;
        if (field) requestAnimationFrame(() => {
          if (ownsFeedback()) focusModelDefault(field);
        });
      }
    } finally {
      deadline.finish();
      useSessionStore.getState().endAgentRequest(request);
      saving.current = false;
      if (ownsFeedback()) setBusy(false);
    }
  };

  const focusModelDefault = (id: string) => {
    if (!modelDefaults.current) return;
    modelDefaults.current.open = true;
    (modelDefaults.current.querySelector<HTMLElement>(`#${id}:enabled`) ??
      modelDefaults.current.querySelector("summary"))?.focus();
  };

  const runAgentLifecycleAction = async (
    agent: Agent,
    action: "archive" | "unarchive",
    messages: { failed: string; timeout: string },
  ): Promise<boolean> => {
    setAgentOpPending(agent.id, true);
    return withAgentRequest(async (request) => {
      const deadline = new RequestDeadline();
      try {
        try {
          const receipt = await deadline.wait((async () => {
            const res = await fetch(`${API}/${encodeURIComponent(agent.id)}/${action}`, {
              method: "POST",
              headers,
              signal: deadline.signal,
            });
            if (!res.ok) {
              const detail = await res.json().catch(() => null);
              throw new Error(detail?.detail || messages.failed);
            }
            return await readAgentReceipt(res, agent.id);
          })());
          if (receipt === null) throw new Error(messages.timeout);
          upsertAgent(receipt, request);
          const current = useSessionStore.getState();
          return action === "archive"
            ? agentRequestIsCurrent(request, current) && current.archivedAgents.some((row) => row.id === agent.id)
            : true;
        } finally {
          deadline.finish();
          setAgentOpPending(agent.id, false);
        }
      } catch (e) {
        if (isCurrent() && agentRequestIsCurrent(request, useSessionStore.getState())) {
          setError(e instanceof Error ? e.message : messages.failed);
        }
        await refreshAgents(request, knownAgentScope()).catch(() => {});
        return false;
      }
    }, knownAgentScope());
  };

  // Archive from either tab: the form's header button archives the agent
  // being edited and leaves the page; the All tab's row button archives that
  // row and stays, so the row visibly moves to the Archived section.
  const archiveAgent = async (agent: Agent): Promise<boolean> => {
    if (!isCurrent() || saving.current || agent.is_system || pendingAgentOpsRef.current.has(agent.id)) return false;
    if (!window.confirm(`Archive "${agent.name}"? You can restore it later.`))
      return false;
    return runAgentLifecycleAction(agent, "archive", {
      failed: "Failed to archive agent",
      timeout: "Archive result unknown (timed out after 30 seconds). Refresh agents to check current status.",
    });
  };

  const archive = async () => {
    if (editing && (await archiveAgent(editing)) && isCurrent()) showChat();
  };

  // Restoring stays on the All tab: the agent reappears under "In sidebar"
  // (the server pins what it restores), which is the confirmation.
  const restore = async (agent: Agent) => {
    if (!isCurrent() || saving.current || pendingAgentOpsRef.current.has(agent.id)) return;
    setError(null);
    await runAgentLifecycleAction(agent, "unarchive", {
      failed: "Failed to restore agent",
      timeout: "Restore result unknown (timed out after 30 seconds). Refresh agents to check current status.",
    });
  };

  const togglePin = async (agent: Agent, pinned: boolean) => {
    if (!isCurrent() || saving.current) return;
    setError(null);
    await withAgentRequest(async (request) => {
      try {
        upsertAgent(await setAgentPinned(token, agent.id, pinned), request);
      } catch (e) {
        if (isCurrent() && agentRequestIsCurrent(request, useSessionStore.getState())) setError(e instanceof Error ? e.message : "Failed to update the sidebar");
        await refreshAgents(request, knownAgentScope()).catch(() => {});
      }
    }, knownAgentScope());
  };

  const chat = async (agent: Agent) => {
    const onAll = () => isCurrent() && useSessionStore.getState().pageTab === "all";
    if (!onAll()) return;
    retireChat.current?.();
    const current = () => retireChat.current === retire && onAll();
    const unsubscribe = useSessionStore.subscribe(() => { if (!current()) retire(); });
    const retire = () => {
      unsubscribe();
      if (retireChat.current === retire) retireChat.current = null;
    };
    retireChat.current = retire;
    setError(null);
    try {
      await openAgentChat(agent.id, current);
    } catch (e) {
      if (current()) setError(e instanceof Error ? e.message : "Failed to open a session");
    } finally {
      retire();
    }
  };

  const canEditBinding = () => isCurrent() && !saving.current && useSessionStore.getState().pageTab === "form";

  const publishBinding = (id: string, edit?: ConnectorBindingEdit, confirmed?: boolean) => {
    if (!isCurrent()) return;
    if (confirmed !== undefined) setConnectorBindings((current) => {
      if (current.status !== "ready" || current.ids.includes(id) === confirmed) return current;
      return { status: "ready", ids: confirmed ? [...current.ids, id] : current.ids.filter((item) => item !== id) };
    });
    setConnectorEdits((current) => ({ ...current, [id]: edit }));
  };

  // The caller already owns this installation. Leaving the form only retires
  // publication, not settlement of a reservation we know about.
  const settleBinding = async (agentId: string, installationId: string, operationId: string, kind: "reservation" | "update") => {
    publishBinding(installationId, { status: kind === "reservation" ? "settling" : "checking", operationId });
    try {
      const result = await settleAgentConnector(token, agentId, installationId, operationId);
      publishBinding(installationId, { status: result.disposition }, result.enabled);
    } catch {
      publishBinding(installationId, kind === "reservation"
        ? { status: "unsettled", operationId }
        : { status: "unknown", operationId, checkFailed: true });
    }
  };

  const toggleConnector = async (installationId: string, enabled: boolean) => {
    if (!editing || connectorBindings.status !== "ready" || !canEditBinding()
      || pendingConnectors.current.has(installationId) || bindingEditBlocked(connectorEdits[installationId])) return;
    const agentId = editing.id;
    const startedBeforeSave = saveVersion.current;
    const previous = connectorEdits[installationId];
    let intentId: string;
    try {
      intentId = (previous?.status === "not_sent" ? previous.intentId : undefined) ?? newSubmissionId();
    } catch {
      publishBinding(installationId, { status: "not_sent" });
      return;
    }
    pendingConnectors.current.add(installationId);
    publishBinding(installationId, { status: "preparing", enabled });
    try {
      const reservation = await reserveAgentConnector(token, agentId, installationId, {
        enabled, intent_id: intentId,
      }).catch(() => null);
      if (!reservation) {
        publishBinding(installationId, { status: "not_sent", intentId });
        return;
      }
      const operationId = reservation.operation_id;
      if (reservation.settlement) {
        const { disposition, enabled: current } = reservation.settlement;
        publishBinding(installationId, { status: disposition }, current);
        return;
      }
      if (!reservation.reserved) {
        publishBinding(installationId, { status: "unknown", operationId });
        return;
      }
      if (!canEditBinding() || startedBeforeSave !== saveVersion.current) {
        await settleBinding(agentId, installationId, operationId, "reservation");
        return;
      }
      publishBinding(installationId, { status: "writing", enabled });
      const result = await applyAgentConnector(token, agentId, installationId, operationId, intentId);
      if (result === "applied") publishBinding(installationId, undefined, enabled);
      else if (result === "rejected") publishBinding(installationId, { status: "rejected" });
      else publishBinding(installationId, { status: "unknown", operationId });
    } finally {
      pendingConnectors.current.delete(installationId);
    }
  };

  const checkConnectorUpdate = async (installationId: string) => {
    const edit = connectorEdits[installationId];
    if (!editing || !canEditBinding() || (edit?.status !== "unknown" && edit?.status !== "unsettled")
      || pendingConnectors.current.has(installationId)) return;
    pendingConnectors.current.add(installationId);
    try {
      await settleBinding(editing.id, installationId, edit.operationId, edit.status === "unsettled" ? "reservation" : "update");
    } finally {
      pendingConnectors.current.delete(installationId);
    }
  };

  const backendCreds = credentials.filter((c) => c.backend === backend);
  const hostNative = usesHostNativeSignIn(backend, engineCatalog);
  const engineOptions = engineCatalog?.supported ?? (backend ? [backend] : []);
  const defaultModel = readCatalog?.default_model;
  const selectedModel = modelOption(catalog, model);
  const modelName = modelOption(antigravity ? menu : catalog, model)?.name ?? (model || defaultModel || "Engine default");
  const engineDefaultModel = modelOption(menu, defaultModel)?.name ?? defaultModel;
  const modelEfforts = selectedModel?.reasoning_efforts ?? catalog?.reasoning_efforts;
  const effortPending = effortSupport(catalog, model) === "unknown";
  const defaultEffort = backend === "codex" ? codexDefaultReasoningEffort(readCatalog, selectedModel)
    : antigravity ? selectedModel?.default_reasoning_effort : readCatalog?.default_reasoning_effort;
  const defaultEffortLabel = defaultEffort && (selectedModel?.reasoning_effort_labels?.[defaultEffort] ?? defaultEffort);
  const modelTiers = selectedModel?.service_tiers ?? catalog?.service_tiers;

  return (
    <div className="agent-form-page agent-settings flex min-h-0 flex-1 flex-col">
      <PageHeader
        crumbs={[
          "Agents",
          tab === "all" ? "All" : editingAgentId ? editing?.name ?? initialDraft.name : "New Agent",
        ]}
        onToggleSidebar={onToggleSidebar}
        actions={
          <>
            {!isMobileDrawer && (
              <TabSwitch
                tab={tab}
                setTab={setTab}
                allCount={agents.length + archived.length}
                allComplete={archivedRead.loaded && !archivedRead.invalidated}
                formLabel={editingAgentId ? "Edit" : "Create"}
              />
            )}
            {tab === "form" && (
              <>
                <button
                  type="button"
                  className="btn-agent-cancel inline-flex min-h-9 items-center whitespace-nowrap px-2 text-[13.5px] text-gray-800 transition-colors hover:text-gray-950"
                  onClick={showChat}
                >
                  Cancel
                </button>
                <Button
                  type="button"
                  className="btn-agent-save min-h-9 whitespace-nowrap px-2.5"
                  size="sm"
                  onClick={save}
                  disabled={busy || !name.trim() || !backend || pendingControls}
                >
                  {editingAgentId ? "Save Agent" : "Create Agent"}
                </Button>
              </>
            )}
          </>
        }
      />

      {isMobileDrawer && (
        <div className="agent-form-subbar flex shrink-0 items-center border-b border-gray-200 bg-background px-3 py-1.5">
          <TabSwitch
            tab={tab}
            setTab={setTab}
            allCount={agents.length + archived.length}
            allComplete={archivedRead.loaded && !archivedRead.invalidated}
            formLabel={editingAgentId ? "Edit" : "Create"}
          />
        </div>
      )}

      <div className="page-body">
        <div className="mx-auto w-full max-w-4xl">
          {unconfirmed && tab === "form" && (
            <div role="alert" className="mb-4 rounded-lg border border-warn-border p-3 text-sm">
              <p>Save result unknown. Your draft is still here. Check the saved values before saving again.</p>
              <button type="button" className="underline" disabled={busy || unconfirmed.check === "reading"}
                onClick={() => void checkSaved(unconfirmed)}>
                {unconfirmed.check === "reading" ? "Checking…" : "Check saved values"}
              </button>
              {unconfirmed.check === "failed" && <p>Could not read saved values. Try checking again.</p>}
              {unconfirmed.check === "ready" && !savedRows.length && <p>No matching agent was found.</p>}
              {savedRows.map(row => (
                <div key={row.id} className="mt-2 max-h-48 overflow-auto break-words">
                  <strong>{editingAgentId ? "Saved values" : "Agent with this name"}{row.archived && " (archived)"}</strong>
                  {unconfirmed.fields.map(field => {
                    const value = row[field];
                    if (Array.isArray(value)) return <div key={field}>
                      {fieldLabels[field]}: {!value.length && "—"}
                      {value.map((item, index) => <div key={index} className="mt-1 border-l pl-2 whitespace-pre-wrap">
                        <strong>{item.name}</strong>
                        <p>Description: {item.description || "—"}</p>
                        <p>Prompt: {item.prompt || "—"}</p>
                        <p>Model: {item.model || "Inherit"}</p>
                        <p>Tools: {item.tools.join(", ") || "Inherit"}</p>
                      </div>)}
                    </div>;
                    const display = field === "credential_id" && value ? signInLabel(credentials, value) : value;
                    return <p key={field} className="whitespace-pre-wrap">{fieldLabels[field]}: {display || "—"}</p>;
                  })}
                </div>
              ))}
            </div>
          )}
          {error && (
            <div className="agent-form-error mb-4 rounded-lg border border-danger-border bg-danger-bg px-3.5 py-2.5 text-[13px] text-destructive">
              {error}
            </div>
          )}

          {tab === "all" ? (
            <>
            {archivedRead.loading && <p role="status">Loading all agents…</p>}
            {archivedRead.error && <p role="alert">Agents not synchronized: {archivedRead.error}
              <button onClick={() => void refreshAgents(undefined, "all").catch(() => {})}>Refresh agents</button>
            </p>}
            <AgentLibrary
              busy={busy}
              pendingAgentOps={pendingAgentOps}
              live={agents}
              archived={archived}
              sessionCount={(id) =>
                sessions.filter(
                  (x) => x.agent_id === id && x.origin !== "app"
                ).length
              }
              onTogglePin={togglePin}
              onChat={chat}
              onEdit={(a) => openAgentForm(a.id)}
              onArchive={archiveAgent}
              onRestore={restore}
            />
            </>
          ) : (
            <fieldset disabled={busy} className="space-y-6" onClickCapture={freezeEdit} onChangeCapture={freezeEdit}>
              <div className="flex items-start gap-4">
                <div className="mt-7">
                  <EmojiPicker
                    value={avatar}
                    onChange={setAvatar}
                    fallback={(name.trim()[0] || "A").toUpperCase()}
                  />
                </div>
                <div className="grid flex-1 gap-4 md:grid-cols-2">
                  <div className="space-y-2">
                    <Label htmlFor="agent-name">Name</Label>
                    <Input
                      id="agent-name"
                      className="agent-name-input w-full"
                      value={name}
                      onChange={(e) => setName(e.target.value)}
                      placeholder="sre-ops"
                      disabled={!!editing?.is_system}
                      autoFocus={!editingAgentId}
                    />
                  </div>
                  <div className="space-y-2">
                    <Label htmlFor="agent-role">One-line role</Label>
                    <Input
                      id="agent-role"
                      className="agent-role-input"
                      value={description}
                      onChange={(e) => setDescription(e.target.value)}
                      placeholder="Production stability triage & release checkup"
                    />
                  </div>
                </div>
              </div>

              <div className="space-y-2">
                <Label htmlFor="agent-prompt">System prompt</Label>
                <textarea
                  id="agent-prompt"
                  className="agent-prompt-input min-h-32 w-full rounded-xl border border-gray-400 bg-card px-4 py-3 text-[13.5px] leading-relaxed text-gray-900 outline-none transition-colors placeholder:text-gray-600 focus:border-primary focus:ring-[3px] focus:ring-primary/10"
                  value={systemPrompt}
                  onChange={(e) => setSystemPrompt(e.target.value)}
                  placeholder="You are a senior SRE. Pull evidence via connectors first, then give an initial read with actionable advice. All write operations request approval first — humans make the final call."
                />
              </div>

              <div className="grid gap-6 md:grid-cols-2">
                <section className="space-y-3" aria-labelledby="agent-conversation-defaults">
                  <h2 id="agent-conversation-defaults" className="text-sm font-semibold">Conversation defaults</h2>
                  <Label id="agent-backend-label">Default engine</Label>
                  <div className="agent-backend-select grid grid-cols-2 gap-3 sm:grid-cols-3" role="radiogroup" aria-labelledby="agent-backend-label">
                    {engineOptions.map((b) => {
                      const picked = backend === b;
                      const detected = engineCatalog?.available.includes(b);
                      return (
                        <button
                          key={b}
                          type="button"
                          className={`agent-backend-option btn-agent-backend-${b} rounded-xl border px-4 py-3 text-left transition-colors ${
                            picked
                              ? "border-primary-200 bg-primary-50"
                              : "border-gray-400 hover:bg-gray-50"
                          }`}
                          disabled={!engineCatalog}
                          onClick={() => setBackendChoice(b)}
                          role="radio"
                          aria-checked={picked}
                        >
                          <span className="flex items-center gap-2">
                            <span
                              className={`inline-block size-1.5 rounded-full ${
                                detected ? "bg-success" : "bg-gray-500"
                              }`}
                            />
                            <span
                              className={`font-mono text-[12.5px] ${
                                picked ? "font-semibold text-primary" : "text-gray-900"
                              }`}
                            >
                              {backendLabel(b, engineCatalog)}
                            </span>
                          </span>
                          {detected === false && <span className="text-xs text-muted-foreground">CLI not detected</span>}
                        </button>
                      );
                    })}
                  </div>
                  <BackendCatalogStatus read={backendRead} />
                  {engineCatalog && <TurnLimits catalog={engineCatalog} backend={backend} />}
                  {hostNative ? <p className="text-xs text-muted-foreground">{hostNativeSignIn}</p> : <>
                  <Label htmlFor="agent-credential">Default sign-in</Label>
                  <select
                    id="agent-credential"
                    className="agent-credential-select h-9 w-full rounded-lg border border-border bg-card px-3 text-sm"
                    value={credentialId}
                    onChange={(e) => editEngine({ credentialId: e.target.value })}
                    disabled={!backend}
                  >
                    <option value="">Host default sign-in</option>
                    {credentialId && !backendCreds.some((c) => c.id === credentialId) && (
                      <option value={credentialId}>{signInLabel(credentials, credentialId)}</option>
                    )}
                    {backendCreds.map((c) => (
                      <option key={c.id} value={c.id}>
                        {signInLabel(credentials, c.id)}
                      </option>
                    ))}
                  </select>
                  </>}
                  <details ref={modelDefaults} className="group border-t border-border pt-3">
                    <summary className="cursor-pointer text-sm font-medium">
                      <span>Model defaults</span>
                      <span className="ml-2 text-xs font-normal text-muted-foreground group-open:hidden">{modelName}</span>
                    </summary>
                    <div className="mt-3 space-y-3">
                      <ModelSelect
                        id="agent-model" value={model} onChange={(model) => editEngine({ model })} catalog={antigravity ? menu : catalog}
                        disabled={busy || !backend} allowClear={allowClear}
                        inherited={engineDefaultModel ? `Engine default (${engineDefaultModel})` : "Engine default"}
                      />
                      {(reasoningEffort || modelEfforts?.length || effortPending) ? (
                        <ReasoningEffortSelect
                          id="agent-reasoning-effort" value={reasoningEffort} onChange={(reasoningEffort) => editEngine({ reasoningEffort })}
                          model={model} catalog={catalog} disabled={busy} allowClear={allowClear}
                          inherited={`Engine default${defaultEffortLabel ? ` (${defaultEffortLabel})` : ""}`}
                        />
                      ) : null}
                      {(serviceTier || modelTiers?.includes("fast")) && (
                        <ServiceTierSelect
                          id="agent-service-tier" value={serviceTier} onChange={(serviceTier) => editEngine({ serviceTier })}
                          model={model} catalog={catalog} disabled={busy} allowClear={allowClear} inherited="Normal (default)"
                        />
                      )}
                      {pendingControls && !loadingCatalog && !catalogError && <p role="alert" className="text-xs text-destructive">
                        Choose a verified model and a supported reasoning effort.
                      </p>}
                    </div>
                  </details>
                  {loadingCatalog && <ModelLookupStatus cancel={cancel} hasNames={!!menu?.models?.length}
                    source={!antigravity ? undefined : model ? "Agent default" : "Engine default"} />}
                  {catalogError && <div className="flex flex-wrap items-center gap-2 text-xs text-destructive">
                    <p>{catalogError}</p><Button type="button" size="sm" variant="outline" onClick={retryCatalog}>Retry catalog</Button>
                  </div>}
                </section>

                <div className="space-y-2">
                  <Label>
                    Connectors
                    {!editingAgentId && (
                      <span className="ml-2 font-normal text-gray-700">
                        enable after creating
                      </span>
                    )}
                  </Label>
                  {editingAgentId && connectorBindings.status === "loading" && (
                    <p role="status" className="text-xs text-gray-700">Loading Connector bindings…</p>
                  )}
                  {editingAgentId && connectorBindings.status === "failed" && (
                    <div className="flex flex-wrap items-center gap-2">
                      <p role="alert" className="text-xs text-destructive">Could not load Connector bindings.</p>
                      <Button type="button" variant="outline" size="sm" onClick={() => {
                        if (isCurrent() && !saving.current) setConnectorBindings({ status: "loading" });
                      }}>
                        Retry
                      </Button>
                    </div>
                  )}
                  <div className="agent-connectors card divide-y divide-gray-300">
                    {installations.map((inst) => {
                      const edit = connectorEdits[inst.id];
                      const checkLabel = edit?.status === "unsettled" ? "Check reservation" : "Check update";
                      const on = edit?.status === "preparing" || edit?.status === "writing"
                        ? edit.enabled
                        : connectorBindings.status === "ready" && connectorBindings.ids.includes(inst.id);
                      const disabled = !editing || connectorBindings.status !== "ready" || bindingEditBlocked(edit);
                      return (
                        <div key={inst.id} className="px-4 py-3">
                          <label className={`flex items-center gap-3 ${disabled ? "cursor-not-allowed opacity-60" : "cursor-pointer"}`}>
                            <input
                              type="checkbox"
                              className="size-4 accent-[hsl(var(--primary-600))]"
                              checked={on}
                              disabled={disabled}
                              onChange={(e) => void toggleConnector(inst.id, e.target.checked)}
                            />
                            <span className="truncate text-[13.5px] text-gray-900">{inst.label}</span>
                            <span className="ml-auto font-mono text-[11px] text-gray-700">{inst.kind}</span>
                          </label>
                          {edit && (
                            <div className="mt-2 flex flex-wrap items-center gap-2">
                              <p role="status" className="text-xs text-gray-700">
                                {edit.status === "unknown" && edit.checkFailed
                                  ? "Could not check update. Try again."
                                  : bindingStatusText[edit.status]}
                              </p>
                              {(edit.status === "unknown" || edit.status === "unsettled") && (
                                <Button type="button" variant="outline" size="sm"
                                  aria-label={`${checkLabel} for ${inst.label}`}
                                  title={edit.status === "unsettled" ? "Close the unused reservation"
                                    : "Confirm whether the update applied and prevent a delayed write"}
                                  onClick={() => void checkConnectorUpdate(inst.id)}>
                                  {checkLabel}
                                </Button>
                              )}
                            </div>
                          )}
                        </div>
                      );
                    })}
                    {installations.length === 0 && (
                      <p className="px-4 py-3 text-[13px] text-gray-700">
                        No connectors installed yet.
                      </p>
                    )}
                  </div>
                </div>
              </div>

              <div className="grid gap-6 md:grid-cols-2">
                <div className="space-y-2">
                  <Label htmlFor="agent-tool-allow">Allowed tools</Label>
                  <textarea
                    id="agent-tool-allow"
                    className="agent-tool-allow min-h-20 w-full rounded-xl border border-gray-400 bg-card px-4 py-3 font-mono text-[12.5px] text-gray-900 outline-none transition-colors placeholder:text-gray-600 focus:border-primary focus:ring-[3px] focus:ring-primary/10"
                    value={toolAllow}
                    onChange={(e) => setToolAllow(e.target.value)}
                    disabled={!toolPolicy?.allow && !toolAllow}
                    aria-describedby="agent-tool-allow-help"
                    placeholder="allow (one per line) — empty allows everything"
                  />
                  <p id="agent-tool-allow-help" className="text-xs text-gray-700">
                    {toolPolicy?.allow ? "Leave blank to allow all."
                      : toolPolicy ? (toolAllow ? "Clear the saved value for this engine." : "Unavailable for this engine.")
                      : "Tool support is unavailable."}
                  </p>
                </div>
                <div className="space-y-2">
                  <Label htmlFor="agent-tool-deny">
                    Denied tools
                  </Label>
                  <textarea
                    id="agent-tool-deny"
                    className="agent-tool-deny min-h-20 w-full rounded-xl border border-gray-400 bg-card px-4 py-3 font-mono text-[12.5px] text-gray-900 outline-none transition-colors placeholder:text-gray-600 focus:border-primary focus:ring-[3px] focus:ring-primary/10"
                    value={toolDeny}
                    onChange={(e) => setToolDeny(e.target.value)}
                    disabled={!toolPolicy?.deny && !toolDeny}
                    aria-describedby={toolPolicy?.deny ? undefined : "agent-tool-deny-help"}
                    placeholder="deny (one per line)"
                  />
                  {!toolPolicy?.deny && <p id="agent-tool-deny-help" className="text-xs text-gray-700">
                    {toolPolicy ? (toolDeny ? "Clear the saved value for this engine." : "Unavailable for this engine.") : "Tool support is unavailable."}
                  </p>}
                </div>
              </div>

              {backend === "claude-code" ? <SubagentEditor value={subagents} onChange={setSubagents} /> : (
                <p className="text-xs text-gray-700">
                  Claude Code sub-agents do not apply to this engine. Switch back to Claude Code to view or edit them.
                </p>
              )}

              {editing && !editing.archived && !editing.is_system && (
                <section
                  className="agent-lifecycle-section space-y-2 rounded-xl border border-warn-border/70 bg-warn-bg/30 p-4"
                  aria-labelledby="agent-lifecycle-heading"
                >
                  <h2 id="agent-lifecycle-heading" className="text-sm font-semibold text-gray-900">
                    Lifecycle
                  </h2>
                  <p className="text-xs leading-relaxed text-gray-700">
                    Archiving hides this agent and archives its sessions without permanently deleting conversation history. You can restore it later from the All tab.
                  </p>
                  <button
                    type="button"
                    className="btn-agent-archive inline-flex min-h-9 items-center gap-1.5 rounded-lg border border-warn-border bg-card px-3 py-1.5 text-[13px] font-medium text-warn-foreground transition-colors hover:bg-warn-bg disabled:opacity-50"
                    onClick={archive}
                    disabled={busy || pendingAgentOps.has(editing.id)}
                  >
                    <IconArchive size={15} />
                    Archive agent
                  </button>
                </section>
              )}
            </fieldset>
          )}
        </div>
      </div>
    </div>
  );
}

/** Sub-agents an agent brings with it (native-subagents.md §6).
 *
 * These are handed to the CLI as session-scoped definitions, so they *add* to
 * the built-in ones (Explore, Plan, general-purpose) rather than replacing
 * them — which is why an empty list is the normal, fully-functional state and
 * the section says so rather than looking unfinished.
 */
function SubagentEditor({
  value,
  onChange,
}: {
  value: SubagentDefinition[];
  onChange: (next: SubagentDefinition[]) => void;
}) {
  const update = (i: number, patch: Partial<SubagentDefinition>) =>
    onChange(value.map((sa, n) => (n === i ? { ...sa, ...patch } : sa)));

  return (
    <div className="agent-subagents space-y-3">
      <div className="flex items-center justify-between">
        <Label>Sub-agents</Label>
        <button
          type="button"
          className="btn-subagent-add inline-flex items-center gap-1.5 rounded-lg border border-gray-400 px-2.5 py-1 text-[12.5px] text-gray-900 transition-colors hover:border-primary hover:text-primary"
          onClick={() =>
            onChange([...value, { name: "", description: "", prompt: "", model: null, tools: [] }])
          }
        >
          <IconPlus size={14} />
          Add
        </button>
      </div>

      {value.length === 0 ? (
        <p className="subagent-empty text-[12.5px] text-gray-700">
          Uses the engine’s built-in sub-agents.
        </p>
      ) : (
        <div className="space-y-2.5">
          {value.map((sa, i) => (
            <div
              key={i}
              className="subagent-row space-y-2 rounded-xl border border-gray-400 bg-gray-50 p-3"
            >
              <div className="flex items-center gap-2">
                <input
                  className="subagent-name flex-1 rounded-lg border border-gray-400 bg-card px-3 py-1.5 font-mono text-[12.5px] text-gray-900 outline-none focus:border-primary"
                  value={sa.name}
                  onChange={(e) => update(i, { name: e.target.value })}
                  placeholder="name — how the model addresses it (e.g. reviewer)"
                />
                <button
                  type="button"
                  className="btn-subagent-remove inline-flex size-8 items-center justify-center rounded-lg text-gray-600 transition-colors hover:bg-danger-bg hover:text-destructive"
                  onClick={() => onChange(value.filter((_, n) => n !== i))}
                  aria-label={`Remove ${sa.name || "sub-agent"}`}
                >
                  <IconTrash size={14} />
                </button>
              </div>
              <input
                className="subagent-description w-full rounded-lg border border-gray-400 bg-card px-3 py-1.5 text-[12.5px] text-gray-900 outline-none focus:border-primary"
                value={sa.description ?? ""}
                onChange={(e) => update(i, { description: e.target.value })}
                placeholder="when to use it — the model reads this to decide"
              />
              <textarea
                className="subagent-prompt min-h-16 w-full rounded-lg border border-gray-400 bg-card px-3 py-2 text-[12.5px] text-gray-900 outline-none focus:border-primary"
                value={sa.prompt ?? ""}
                onChange={(e) => update(i, { prompt: e.target.value })}
                placeholder="its own system prompt"
              />
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function TabSwitch({
  tab,
  setTab,
  allCount,
  allComplete,
  formLabel,
}: {
  tab: PageTab;
  setTab: (t: PageTab) => void;
  allCount: number;
  allComplete: boolean;
  formLabel: string;
}) {
  return (
    <div className="form-tabs flex items-center rounded-lg border border-gray-400 bg-gray-50 p-0.5">
      <button
        type="button"
        className={`btn-tab-all rounded-md px-3 py-1 text-[13px] transition-colors ${
          tab === "all"
            ? "bg-card font-semibold text-gray-950 shadow-sm"
            : "text-gray-800"
        }`}
        onClick={() => setTab("all")}
      >
        All{allCount > 0 ? ` ${allCount}${allComplete ? "" : "+"}` : ""}
      </button>
      <button
        type="button"
        className={`btn-tab-create rounded-md px-3 py-1 text-[13px] transition-colors ${
          tab === "form"
            ? "bg-card font-semibold text-gray-950 shadow-sm"
            : "text-gray-800"
        }`}
        onClick={() => setTab("form")}
      >
        {formLabel}
      </button>
    </div>
  );
}

/** The All tab: every agent, as `ItemLibrary` rows. */
function AgentLibrary({
  busy,
  pendingAgentOps,
  live,
  archived,
  sessionCount,
  onTogglePin,
  onChat,
  onEdit,
  onArchive,
  onRestore,
}: {
  busy: boolean;
  pendingAgentOps: ReadonlySet<string>;
  live: Agent[];
  archived: Agent[];
  sessionCount: (id: string) => number;
  onTogglePin: (agent: Agent, pinned: boolean) => void;
  onChat: (agent: Agent) => void;
  onEdit: (agent: Agent) => void;
  onArchive: (agent: Agent) => void;
  onRestore: (agent: Agent) => void;
}) {
  const ordered = [
    ...pinnedInOrder(live),
    ...live.filter((a) => a.pinned === false),
    ...archived,
  ];
  const byId = new Map(ordered.map((a) => [a.id, a]));
  const items: LibraryItem[] = ordered.map((a) => {
    const count = a.archived ? 0 : sessionCount(a.id);
    return {
      id: a.id,
      name: a.name,
      description: a.description || "",
      icon: <span className="tile tile-plain">{a.avatar || "🐙"}</span>,
      meta: a.archived
        ? a.backend
        : `${a.backend} · ${count} session${count === 1 ? "" : "s"}`,
      pinned: a.pinned !== false,
      archived: !!a.archived,
      pinLocked: a.is_system,
      pinDisabled: busy,
    };
  });

  return (
    <ItemLibrary
      noun="agents"
      items={items}
      onTogglePin={(item, pinned) => onTogglePin(byId.get(item.id)!, pinned)}
      actions={(item) => {
        const agent = byId.get(item.id)!;
        if (item.archived) {
          return (
            <Button
              size="sm"
              variant="outline"
              className="btn-restore"
              disabled={busy || pendingAgentOps.has(agent.id)}
              onClick={() => onRestore(agent)}
            >
              Restore
            </Button>
          );
        }
        return (
          <>
            <Button
              size="sm"
              variant="outline"
              className="btn-library-chat"
              onClick={() => onChat(agent)}
            >
              Chat
            </Button>
            <Button
              size="sm"
              variant="ghost"
              className="btn-library-edit"
              onClick={() => onEdit(agent)}
            >
              Edit
            </Button>
            {!agent.is_system && (
              <button
                type="button"
                className="btn-library-archive inline-flex size-8 items-center justify-center rounded-lg text-gray-600 transition-colors hover:bg-warn-bg hover:text-warn-foreground"
                disabled={busy || pendingAgentOps.has(agent.id)}
                onClick={() => onArchive(agent)}
                title="Archive"
                aria-label={`Archive ${agent.name}`}
              >
                <IconArchive size={16} />
              </button>
            )}
          </>
        );
      }}
      empty={
        <>
          <IconUsers size={22} className="mx-auto mb-3 text-gray-600" />
          <p className="text-sm text-gray-900">No agents yet.</p>
        </>
      }
    />
  );
}

function TurnLimits({ catalog, backend }: { catalog: BackendCatalog; backend: string }) {
  const policy = catalog.idle_policy?.[backend];
  if (!policy) return null;
  const { hard_seconds: hard, soft_seconds: soft, profile_hard_seconds: limit,
    profile_soft_seconds: threshold, source, global_below_profile: shortened } = policy;
  const overall = catalog.overall_limit_seconds;
  return <div aria-label="Turn limits" className="space-y-1 rounded-lg bg-muted/50 px-3 py-2 text-xs text-muted-foreground">
    <p>{hard ? `Idle limit ${hard}s` : "Idle checks and warnings are off"} ({source})
      {" · "}{overall ? `Overall limit ${overall}s` : "No overall limit"}</p>
    {hard > 0 && <>
      {shortened && limit != null && <p>The global setting shortens the engine default of {limit}s.</p>}
      <p>{soft != null ? `Warning after ${soft}s` : threshold != null && threshold > 0
        ? `Warnings require a limit above ${threshold}s.` : "No warning configured."}</p>
    </>}
  </div>;
}
