import { useCallback, useEffect, useRef, useState } from "react";
import { IconArrowLeft, IconBolt, IconPlus, IconX } from "@tabler/icons-react";
import type { ConnectorAffectedAgent, ConnectorInstallationInfo } from "../api";
import { ConnectorHttpError, fetchCustomConnectorImpact, fetchInstallationAgents, getOAuthClient } from "../api/connectors";
import { useSessionStore } from "../stores/sessionStore";
import { connectorInstallations, installationWarning, rotationUnconfirmed } from "../lib/connectorInstallations";
import { connectorCatalog } from "../lib/connectorCatalog";
import { ConnectorOAuthOperation, type ConnectorOAuthFlow } from "../lib/connectorOAuth";
import { validateConnectorSetupUrl } from "../lib/externalUrls";
import { PageHeader } from "./PageHeader";
import { Button } from "./ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "./ui/dialog";
import { Input } from "./ui/input";
import { Label } from "./ui/label";

type DisconnectConfirmState = {
  installation: ConnectorInstallationInfo;
  accountGeneration: number;
  token: string;
  impact:
    | { status: "loading" }
    | { status: "ready"; agents: ConnectorAffectedAgent[] }
    | { status: "failed" };
  submitting: boolean;
};

type CustomRemoveConfirmState = {
  kind: string;
  displayName: string;
  version: string;
  accountGeneration: number;
  token: string;
  impact:
    | { status: "loading" }
    | { status: "ready"; count: number }
    | { status: "error"; message: string };
  submitting: boolean;
};

type View = "catalog" | "setup" | "custom";
type FormInstance = {
  accountGeneration: number;
  token: string;
  clientIdEdited: boolean;
  saving: boolean;
};

const REDIRECT_PATH = "/api/connectors/oauth/callback";

/** The Connectors manage page (connectors.md), rendered in the main area.
 *
 * One card per installed connector — kind, account, health dot and its scope
 * tags — with a dashed "add" card closing the grid. Everything stays
 * browser-only: install (OAuth popup), configure a built-in connector's OAuth
 * client, and define a brand-new custom connector, all through the dialog
 * kept below. The page is the design; the flows are the ones that already
 * work. */
export function ConnectorsPage({
  onToggleSidebar,
}: {
  onToggleSidebar: () => void;
}) {
  const token = useSessionStore((s) => s.token);
  const accountGeneration = useSessionStore((s) => s.accountGeneration);
  const catalog = useSessionStore((s) => s.connectorCatalog);
  const catalogRead = useSessionStore((s) => s.connectorCatalogRead);
  const [catalogNotice, setCatalogNotice] = useState<string | null>(null);
  const installations = useSessionStore((s) => s.connectorInstallations);
  const installationRead = useSessionStore((s) => s.connectorRead);
  const [installationError, setInstallationError] = useState<string | null>(null);

  const [open, setOpen] = useState(false);
  const [view, setView] = useState<View>("catalog");
  const [flow, setFlow] = useState<ConnectorOAuthFlow>({ kind: "idle" });
  const operation = useRef<ConnectorOAuthOperation | null>(null);
  const [disconnectConfirm, setDisconnectConfirm] = useState<DisconnectConfirmState | null>(null);
  const disconnectAbortRef = useRef<AbortController | null>(null);
  const disconnectStateRef = useRef<DisconnectConfirmState | null>(null);
  disconnectStateRef.current = disconnectConfirm;
  const [customRemoveConfirm, setCustomRemoveConfirm] = useState<CustomRemoveConfirmState | null>(null);
  const customImpactAbortRef = useRef<AbortController | null>(null);
  const customRemoveStateRef = useRef<CustomRemoveConfirmState | null>(null);
  customRemoveStateRef.current = customRemoveConfirm;
  const pendingDeletesRef = useRef(new Set<string>());

  // Setup-a-built-in form.
  const [setupKind, setSetupKind] = useState("");
  const formInstance = useRef<FormInstance | null>(null);
  const [setupRedirect, setSetupRedirect] = useState("");
  const [clientId, setClientId] = useState("");
  const [clientSecret, setClientSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [formError, setFormError] = useState<string | null>(null);

  // Add-custom-connector form.
  const blankCustom = {
    kind: "",
    display_name: "",
    authorize_url: "",
    token_url: "",
    scopes: "",
    pkce: false,
    api_base: "",
    client_id: "",
    client_secret: "",
  };
  const [custom, setCustom] = useState({ ...blankCustom });

  // The redirect URI to register with a provider — what the browser is hitting.
  const browserRedirect = `${window.location.origin}${REDIRECT_PATH}`;
  const setupEntry = catalog.find((c) => c.kind === setupKind);
  const safeSetupUrl = setupEntry?.setup_url
    ? validateConnectorSetupUrl(setupEntry.kind, setupEntry.setup_url)
    : null;

  const closeDisconnectConfirm = useCallback(() => {
    disconnectAbortRef.current?.abort();
    disconnectAbortRef.current = null;
    disconnectStateRef.current = null;
    setDisconnectConfirm(null);
  }, []);

  const closeCustomRemoveConfirm = useCallback(() => {
    customImpactAbortRef.current?.abort();
    customImpactAbortRef.current = null;
    customRemoveStateRef.current = null;
    setCustomRemoveConfirm(null);
  }, []);

  useEffect(() => {
    if (formInstance.current && !currentForm(formInstance.current)) {
      resetDialog();
      setOpen(false);
    }
    if (disconnectStateRef.current &&
      (disconnectStateRef.current.accountGeneration !== accountGeneration || disconnectStateRef.current.token !== token)) {
      closeDisconnectConfirm();
    }
    if (customRemoveStateRef.current &&
      (customRemoveStateRef.current.accountGeneration !== accountGeneration || customRemoveStateRef.current.token !== token)) {
      closeCustomRemoveConfirm();
    }
    if (!token) return;
    void connectorCatalog.refresh();
    void connectorInstallations.refresh();
    setInstallationError(null);
    setCatalogNotice(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [token, accountGeneration]);

  useEffect(() => {
    const active = disconnectStateRef.current;
    if (!active) return;
    if (!installations.some((row) => row.id === active.installation.id)) {
      closeDisconnectConfirm();
    }
  }, [installations, closeDisconnectConfirm]);

  useEffect(() => {
    const active = customRemoveStateRef.current;
    if (!active) return;
    const match = catalog.find((entry) => entry.kind === active.kind && entry.custom);
    if (!match || !match.definition_version || match.definition_version !== active.version) {
      closeCustomRemoveConfirm();
    }
  }, [catalog, closeCustomRemoveConfirm]);

  useEffect(() => () => {
    formInstance.current = null;
    operation.current?.retire();
    disconnectAbortRef.current?.abort();
    customImpactAbortRef.current?.abort();
  }, []);

  const currentForm = (instance: FormInstance) => formInstance.current === instance
    && useSessionStore.getState().accountGeneration === instance.accountGeneration
    && useSessionStore.getState().token === instance.token;

  const retireLogin = () => {
    operation.current?.retire();
    operation.current = null;
    setFlow({ kind: "idle" });
  };

  const beginForm = (): FormInstance => {
    retireLogin();
    const instance = { accountGeneration, token, clientIdEdited: false, saving: false };
    formInstance.current = instance;
    setBusy(false);
    setFormError(null);
    return instance;
  };

  const backToCatalog = () => {
    formInstance.current = null;
    setBusy(false);
    setFormError(null);
    setView("catalog");
  };

  const resetDialog = () => {
    backToCatalog();
    retireLogin();
    closeCustomRemoveConfirm();
    setInstallationError(null);
    setClientId("");
    setClientSecret("");
    setCustom({ ...blankCustom });
  };

  // --- OAuth install (popup + poll) ---------------------------------------

  const connect = (kind: string, installationId?: string) => {
    operation.current?.retire();
    const login = new ConnectorOAuthOperation(setFlow, () => {
      setFlow({ kind: "idle" });
      setOpen(false);
    });
    operation.current = login;
    void login.start(kind, installationId);
  };

  // --- configure a built-in connector's OAuth client ----------------------

  const oauthPending = flow.kind === "waiting" || flow.kind === "cancelling";

  const openSetup = async (kind: string) => {
    if (oauthPending) return;
    const instance = beginForm();
    setSetupKind(kind);
    setClientId("");
    setClientSecret("");
    setSetupRedirect(browserRedirect);
    setView("setup");
    try {
      const cfg = await getOAuthClient(token, kind);
      if (!currentForm(instance)) return;
      setSetupRedirect(cfg.redirect_uri || browserRedirect);
      if (!instance.clientIdEdited && cfg.client_id) setClientId(cfg.client_id);
    } catch {
      // keep the browser-derived redirect
    }
  };

  const saveForm = async (write: () => Promise<unknown>) => {
    const instance = formInstance.current;
    if (!instance || !currentForm(instance) || instance.saving) return;
    instance.saving = true;
    setBusy(true);
    setFormError(null);
    try {
      await write();
      if (currentForm(instance)) { setCatalogNotice("Connector saved."); resetDialog(); }
    } catch (e) {
      if (currentForm(instance)) setFormError((e as Error).message);
    } finally {
      instance.saving = false;
      if (currentForm(instance)) setBusy(false);
    }
  };

  const saveSetup = () =>
    saveForm(() => connectorCatalog.configure(setupKind, clientId.trim(), clientSecret.trim()));

  // --- add a custom connector ---------------------------------------------

  const saveCustom = () =>
    saveForm(() =>
      connectorCatalog.create({
        kind: custom.kind.trim(),
        display_name: custom.display_name.trim() || custom.kind.trim(),
        authorize_url: custom.authorize_url.trim(),
        token_url: custom.token_url.trim(),
        scopes: custom.scopes.split(/[\s,]+/).filter(Boolean),
        pkce: custom.pkce,
        api_base: custom.api_base.trim(),
        client_id: custom.client_id.trim(),
        client_secret: custom.client_secret.trim(),
      }),
    );

  const loadCustomConnectorImpact = (target: { kind: string; displayName: string; version: string; accountGeneration: number; token: string }) => {
    customImpactAbortRef.current?.abort();
    const controller = new AbortController();
    customImpactAbortRef.current = controller;
    const nextState: CustomRemoveConfirmState = {
      ...target,
      impact: { status: "loading" },
      submitting: false,
    };
    customRemoveStateRef.current = nextState;
    setCustomRemoveConfirm(nextState);
    void fetchCustomConnectorImpact(target.token, target.kind, target.version, controller.signal).then(
      (impact) => {
        if (controller.signal.aborted) return;
        const current = customRemoveStateRef.current;
        const store = useSessionStore.getState();
        if (!current || current.kind !== target.kind || current.version !== target.version ||
            store.accountGeneration !== target.accountGeneration || store.token !== target.token) return;
        if (impact.definition_version !== target.version) {
          closeCustomRemoveConfirm();
          setInstallationError("Connector definition changed. Refresh the catalog and select it again.");
          void connectorCatalog.refresh();
          return;
        }
        setCustomRemoveConfirm({ ...current, impact: { status: "ready", count: impact.installation_count } });
      },
      (error: unknown) => {
        if (controller.signal.aborted) return;
        const current = customRemoveStateRef.current;
        const store = useSessionStore.getState();
        if (!current || current.kind !== target.kind || current.version !== target.version ||
            store.accountGeneration !== target.accountGeneration || store.token !== target.token) return;
        if (error instanceof ConnectorHttpError && (error.status === 404 || error.status === 409)) {
          closeCustomRemoveConfirm();
          setInstallationError("Connector definition changed or was removed. Refresh the catalog and select it again.");
          void connectorCatalog.refresh();
          return;
        }
        setCustomRemoveConfirm({
          ...current,
          impact: {
            status: "error",
            message: error instanceof Error ? error.message : "Could not check installation impact.",
          },
        });
      },
    );
  };

  const requestRemoveCustom = (entry: { kind: string; display_name: string; definition_version?: string | null }) => {
    if (oauthPending) return;
    setInstallationError(null);
    if (!entry.definition_version) {
      closeCustomRemoveConfirm();
      setInstallationError("Connector definition version is unavailable. Refresh the catalog and select it again.");
      void connectorCatalog.refresh();
      return;
    }
    const store = useSessionStore.getState();
    loadCustomConnectorImpact({
      kind: entry.kind,
      displayName: entry.display_name,
      version: entry.definition_version,
      accountGeneration: store.accountGeneration,
      token: store.token,
    });
  };

  const confirmRemoveCustom = async () => {
    const active = customRemoveStateRef.current;
    if (!active || active.impact.status !== "ready" || active.submitting) return;
    const lockKey = `custom:${active.kind}`;
    if (pendingDeletesRef.current.has(lockKey)) return;
    pendingDeletesRef.current.add(lockKey);
    const original = useSessionStore.getState();
    if (original.accountGeneration !== active.accountGeneration || original.token !== active.token) {
      pendingDeletesRef.current.delete(lockKey);
      closeCustomRemoveConfirm();
      return;
    }
    setCustomRemoveConfirm((prev) => prev && prev.kind === active.kind && prev.version === active.version ? { ...prev, submitting: true } : prev);
    setInstallationError(null);
    try {
      await connectorCatalog.remove(active.kind, active.version);
      const now = useSessionStore.getState();
      if (now.accountGeneration !== active.accountGeneration || now.token !== active.token) return;
      closeCustomRemoveConfirm();
      setCatalogNotice("Connector removed.");
    } catch (error) {
      const now = useSessionStore.getState();
      if (now.accountGeneration === active.accountGeneration && now.token === active.token) {
        if (error instanceof ConnectorHttpError && error.status === 409) {
          closeCustomRemoveConfirm();
          setInstallationError("Connector definition changed before removal. Refresh the catalog and select it again.");
        } else {
          closeCustomRemoveConfirm();
          setInstallationError(`Could not remove connector definition: ${(error as Error).message}`);
        }
      }
    } finally {
      pendingDeletesRef.current.delete(lockKey);
    }
  };

  const handleOpenChange = (v: boolean) => {
    if (!v && flow.kind === "cancelling") return;
    if (!v && flow.kind === "waiting") {
      operation.current?.cancel();
      return;
    }
    if (!v) resetDialog();
    setOpen(v);
  };

  const requestDisconnect = (inst: ConnectorInstallationInfo) => {
    disconnectAbortRef.current?.abort();
    const controller = new AbortController();
    disconnectAbortRef.current = controller;
    const store = useSessionStore.getState();
    const nextState: DisconnectConfirmState = {
      installation: inst,
      accountGeneration: store.accountGeneration,
      token: store.token,
      impact: { status: "loading" },
      submitting: false,
    };
    disconnectStateRef.current = nextState;
    setDisconnectConfirm(nextState);
    setInstallationError(null);
    void fetchInstallationAgents(store.token, inst.id, controller.signal).then(
      (agents) => {
        if (controller.signal.aborted) return;
        const current = disconnectStateRef.current;
        const now = useSessionStore.getState();
        if (!current || current.installation.id !== inst.id ||
            now.accountGeneration !== nextState.accountGeneration || now.token !== nextState.token) return;
        setDisconnectConfirm({ ...current, impact: { status: "ready", agents } });
      },
      (error: unknown) => {
        if (controller.signal.aborted) return;
        const current = disconnectStateRef.current;
        const now = useSessionStore.getState();
        if (!current || current.installation.id !== inst.id ||
            now.accountGeneration !== nextState.accountGeneration || now.token !== nextState.token) return;
        if (error instanceof ConnectorHttpError && (error.status === 401 || error.status === 403 || error.status === 404)) {
          closeDisconnectConfirm();
          setInstallationError(`Could not inspect connector bindings: ${error.message}`);
          void connectorInstallations.refresh();
          return;
        }
        setDisconnectConfirm({ ...current, impact: { status: "failed" } });
      },
    );
  };

  const confirmDisconnect = async () => {
    const active = disconnectStateRef.current;
    if (!active || active.submitting) return;
    const id = active.installation.id;
    const lockKey = `inst:${id}`;
    if (pendingDeletesRef.current.has(lockKey)) return;
    pendingDeletesRef.current.add(lockKey);
    const original = useSessionStore.getState();
    if (original.accountGeneration !== active.accountGeneration || original.token !== active.token) {
      pendingDeletesRef.current.delete(lockKey);
      closeDisconnectConfirm();
      return;
    }
    setDisconnectConfirm((prev) => prev && prev.installation.id === id ? { ...prev, submitting: true } : prev);
    setInstallationError(null);
    try {
      await connectorInstallations.disconnect(id);
      if (useSessionStore.getState().accountGeneration === active.accountGeneration) {
        closeDisconnectConfirm();
      }
    } catch (error) {
      if (useSessionStore.getState().accountGeneration === active.accountGeneration) {
        closeDisconnectConfirm();
        setInstallationError(`Could not disconnect: ${(error as Error).message}`);
      }
    } finally {
      pendingDeletesRef.current.delete(lockKey);
    }
  };

  const cu = (k: keyof typeof custom, v: string | boolean) =>
    setCustom((c) => ({ ...c, [k]: v }));

  const redirectBox = (uri: string) => (
    <div className="space-y-1">
      <Label>Redirect URI (register this with the provider)</Label>
      <div className="flex items-center gap-2">
        <code className="flex-1 break-all rounded-md border-[0.7px] border-border bg-muted/40 px-2 py-1.5 text-xs font-mono text-foreground">
          {uri}
        </code>
        <Button
          type="button"
          variant="secondary"
          size="sm"
          className="btn-copy-redirect shrink-0"
          onClick={() => navigator.clipboard?.writeText(uri).catch(() => {})}
        >
          Copy
        </Button>
      </div>
    </div>
  );

  const errorCount = installations.filter(installationWarning).length;

  return (
    <div className="connectors-page flex min-h-0 flex-1 flex-col">
      <PageHeader
        crumbs={["Connectors"]}
        meta={
          <>
            {installations.length} · {installations.length - errorCount} healthy
            {errorCount > 0 && ` · ${errorCount} error`}
          </>
        }
        onToggleSidebar={onToggleSidebar}
        actions={
          <Button
            className="btn-connector-add"
            size="sm"
            onClick={() => {
              resetDialog();
              setOpen(true);
            }}
          >
            + New Connector
          </Button>
        }
      />

      <div className="page-body">
        {!open && catalogNotice && <p role="status" className="mb-3 text-sm">{catalogNotice}</p>}
        {!open && catalogRead.error && <p role="alert" className="mb-3 text-sm text-destructive">
          Catalog not synchronized: {catalogRead.error}
          <button className="ml-2 underline" onClick={() => void connectorCatalog.refresh()}>Refresh catalog</button>
        </p>}
        {!open && installationError && <p role="alert" className="mb-3 text-sm text-destructive">{installationError}</p>}
        {installationRead.error && <p role="alert" className="mb-3 text-sm text-destructive">
          Connections not synchronized: {installationRead.error}
          <button className="ml-2 underline" onClick={() => void connectorInstallations.refresh()}>Refresh connections</button>
        </p>}
        <div className="connector-list grid gap-4 md:grid-cols-2 xl:grid-cols-3">
          {installations.map((inst) => {
            const warning = installationWarning(inst);
            const legacy = inst.kind === "github" && !inst.token_expires_at;
            return (
              <div
                key={inst.id}
                className={`connector-item group card px-5 py-4 transition-colors ${
                  warning ? "border-warn-border bg-warn-bg/40" : ""
                }`}
              >
                <div className="flex items-center gap-2.5">
                  <span className="tile tile-lg tile-blue font-mono text-[10px] uppercase">
                    {inst.kind.slice(0, 2)}
                  </span>
                  <span className="connector-label truncate text-[15px] font-semibold text-gray-950">
                    {inst.label}
                  </span>
                  <span
                    className={`ml-auto inline-block size-2 shrink-0 rounded-full ${
                      warning ? "bg-warn" : "bg-success"
                    }`}
                    aria-label={warning ?? "healthy"}
                  />
                </div>

                <div className="connector-kind mt-3 font-mono text-[11.5px] text-gray-700">
                  <span className="text-primary-300">{inst.kind}</span>
                  {inst.external_account_id && ` · ${inst.external_account_id}`}
                </div>

                <div className="mt-3 flex flex-wrap items-center gap-2">
                  {warning ? (
                    <span className="pill pill-warn text-[10.5px]">{warning}</span>
                  ) : (
                    <span className="pill pill-success text-[10.5px]">
                      <span className="dot" />
                      connected
                    </span>
                  )}
                  {(warning || legacy) && (
                    <button
                      className={`btn-connector-reconnect pill text-[10.5px] ${warning ? "bg-warn text-white" : "text-primary-700"}`}
                      onClick={() => {
                        resetDialog();
                        setOpen(true);
                        connect(inst.kind, inst.id);
                      }}
                    >
                      Reconnect →
                    </button>
                  )}
                  <button
                    type="button"
                    className="btn-connector-delete ml-auto inline-flex min-h-8 min-w-8 items-center justify-center rounded-md text-gray-600 transition-colors hover:bg-danger-bg hover:text-destructive focus-visible:outline-2 focus-visible:outline-primary"
                    onClick={() => requestDisconnect(inst)}
                    title="Disconnect"
                    aria-label={`Disconnect ${inst.label}`}
                  >
                    <IconX size={15} />
                  </button>
                </div>
                {rotationUnconfirmed(inst) && (
                  <p className="mt-2 text-xs text-warn-foreground">
                    Reconnect here with the same GitHub account to keep your Agent bindings.
                  </p>
                )}
              </div>
            );
          })}

          <button
            type="button"
            className="btn-connector-add-card flex min-h-[132px] flex-col items-center justify-center gap-2.5 rounded-xl border border-dashed border-gray-400 text-gray-700 transition-colors hover:border-primary-200 hover:text-primary"
            onClick={() => {
              resetDialog();
              setOpen(true);
            }}
          >
            <span className="inline-flex size-8 items-center justify-center rounded-lg bg-gray-100">
              <IconPlus size={16} />
            </span>
            <span className="text-[13px]">Connect an external API</span>
          </button>
        </div>

        <div className="mt-5 flex items-start gap-3 rounded-xl border border-primary-100 bg-primary-50/60 px-5 py-4">
          <span className="tile tile-lg bg-primary text-white">
            <IconBolt size={15} />
          </span>
          <p className="text-[13px] leading-relaxed text-gray-900">
            Credentials are held centrally and encrypted at rest (Fernet); an
            agent only ever receives the tools, never the secret. Enable a
            connector per agent from that agent's settings.
          </p>
        </div>
      </div>

      <Dialog open={open} onOpenChange={handleOpenChange}>
        <DialogContent className="connector-catalog">
          {catalogNotice && <p role="status" className="text-sm">{catalogNotice}</p>}
          {catalogRead.error && <p role="alert" className="text-sm text-destructive">Catalog not synchronized: {catalogRead.error}</p>}
          {installationError && <p role="alert" className="text-sm text-destructive">{installationError}</p>}
          <Button size="sm" variant="outline" disabled={catalogRead.loading} onClick={() => void connectorCatalog.refresh()}>Refresh catalog</Button>
          {view === "catalog" && (
            <>
              <DialogHeader>
                <DialogTitle>Connectors</DialogTitle>
                <DialogDescription>
                  Connect a third-party account once, then enable it per agent
                  in Agent settings. Tokens are stored encrypted at rest.
                </DialogDescription>
              </DialogHeader>

              {flow.kind === "waiting" && (
                <div className="space-y-1 text-sm text-muted-foreground">
                  <p>Waiting for sign-in…</p>
                  <p>
                    If the tab didn’t open, use this link.{" "}
                    <a
                      href={flow.authorizeUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="text-primary underline"
                    >
                      Open sign-in page
                    </a>
                  </p>
                </div>
              )}
              {flow.kind === "starting" && (
                <p className="text-sm text-muted-foreground">Starting sign-in…</p>
              )}
              {flow.kind === "cancelling" && (
                <p className="text-sm text-muted-foreground">Confirming connection cancellation…</p>
              )}
              {flow.kind === "confirming" && (
                <p className="text-sm text-muted-foreground">Confirming connections…</p>
              )}
              {flow.kind === "error" && (
                <p className="text-sm text-destructive">{flow.message}</p>
              )}

              <div className="flex flex-col gap-2">
                {catalog.map((c) => (
                  <div
                    key={c.kind}
                    className="connector-catalog-item flex items-center gap-3 rounded-lg border-[0.7px] border-border px-3 py-2"
                  >
                    <div className="flex-1 min-w-0">
                      <div className="text-sm font-medium text-foreground">
                        {c.display_name}
                        {c.custom && (
                          <span className="ml-2 text-[10px] uppercase tracking-wider text-muted-foreground">
                            custom
                          </span>
                        )}
                      </div>
                      {!c.available && (
                        <div className="text-xs text-muted-foreground">
                          Needs an OAuth client — set it up.
                        </div>
                      )}
                    </div>
                    {c.custom && (
                      <button
                        type="button"
                        className="btn-connector-remove inline-flex min-h-8 min-w-8 items-center justify-center rounded-md text-muted-foreground hover:bg-danger-bg hover:text-destructive disabled:pointer-events-none disabled:opacity-50"
                        title="Remove connector"
                        aria-label={`Remove ${c.display_name}`}
                        disabled={oauthPending}
                        onClick={() => requestRemoveCustom(c)}
                      >
                        <IconX size={15} />
                      </button>
                    )}
                    {c.available ? (
                      <Button
                        size="sm"
                        className="btn-connector-connect"
                        disabled={flow.kind === "starting" || oauthPending || flow.kind === "confirming"}
                        onClick={() => connect(c.kind)}
                      >
                        Connect
                      </Button>
                    ) : (
                      <Button
                        size="sm"
                        variant="secondary"
                        className="btn-connector-setup"
                        disabled={oauthPending}
                        onClick={() => openSetup(c.kind)}
                      >
                        Set up
                      </Button>
                    )}
                  </div>
                ))}
              </div>

              {customRemoveConfirm && (
                <section
                  role="alertdialog"
                  aria-labelledby="custom-remove-title"
                  className="custom-connector-remove-confirm space-y-3 rounded-lg border border-danger-border bg-danger-bg/40 p-3 text-sm"
                >
                  <p id="custom-remove-title" className="font-semibold text-foreground">
                    Remove {customRemoveConfirm.displayName}?
                  </p>
                  <p className="text-xs text-muted-foreground">
                    Removing this custom connector definition cascades to all installations and its OAuth configuration across all accounts.
                  </p>
                  {customRemoveConfirm.impact.status === "loading" && (
                    <p role="status" className="text-xs text-muted-foreground">
                      Checking affected installations across all accounts…
                    </p>
                  )}
                  {customRemoveConfirm.impact.status === "ready" && (
                    <p className="text-xs text-foreground">
                      {customRemoveConfirm.impact.count === 1
                        ? "1 installation across all accounts at the time of check will be removed."
                        : `${customRemoveConfirm.impact.count} installations across all accounts at the time of check will be removed.`}
                    </p>
                  )}
                  {customRemoveConfirm.impact.status === "error" && (
                    <div className="space-y-1 text-xs text-destructive">
                      <p role="alert">Could not check installation count: {customRemoveConfirm.impact.message}</p>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        onClick={() => loadCustomConnectorImpact({
                          kind: customRemoveConfirm.kind,
                          displayName: customRemoveConfirm.displayName,
                          version: customRemoveConfirm.version,
                          accountGeneration: customRemoveConfirm.accountGeneration,
                          token: customRemoveConfirm.token,
                        })}
                      >
                        Retry impact check
                      </Button>
                    </div>
                  )}
                  <div className="flex justify-end gap-2">
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      disabled={customRemoveConfirm.submitting}
                      onClick={closeCustomRemoveConfirm}
                    >
                      Cancel
                    </Button>
                    <Button
                      type="button"
                      size="sm"
                      variant="destructive"
                      className="btn-confirm-remove-custom"
                      disabled={customRemoveConfirm.impact.status !== "ready" || customRemoveConfirm.submitting}
                      onClick={() => void confirmRemoveCustom()}
                    >
                      {customRemoveConfirm.submitting ? "Removing…" : "Confirm remove"}
                    </Button>
                  </div>
                </section>
              )}

              <Button
                variant="ghost"
                size="sm"
                className="btn-connector-add-custom self-start"
                disabled={oauthPending}
                onClick={() => {
                  if (oauthPending) return;
                  beginForm();
                  setCustom({ ...blankCustom });
                  setView("custom");
                }}
              >
                <IconPlus size={14} /> Add custom connector
              </Button>
            </>
          )}

          {view === "setup" && (
            <>
              <DialogHeader>
                <DialogTitle>Set up {setupEntry?.display_name ?? setupKind}</DialogTitle>
                <DialogDescription>
                  Register an OAuth app with the provider, set its callback to
                  the redirect URI below, then paste the client id and secret.
                </DialogDescription>
              </DialogHeader>
              <div className="space-y-3">
                {setupEntry?.setup_steps && setupEntry.setup_steps.length > 0 && (
                  <ol className="list-decimal space-y-1 pl-5 text-xs text-muted-foreground">
                    {setupEntry.setup_steps.map((s, i) => (
                      <li key={i}>{s}</li>
                    ))}
                  </ol>
                )}
                {setupEntry?.setup_url && (
                  safeSetupUrl ? (
                    <a
                      href={safeSetupUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="connector-setup-link inline-block text-sm text-primary hover:underline"
                    >
                      Open {setupEntry.display_name} developer settings ↗
                    </a>
                  ) : (
                    <p role="alert" className="text-xs text-destructive">
                      Invalid developer settings URL hidden.
                    </p>
                  )
                )}
                {redirectBox(setupRedirect)}
                <div className="space-y-1.5">
                  <Label htmlFor="setup-client-id">Client ID</Label>
                  <Input
                    id="setup-client-id"
                    value={clientId}
                    onChange={(e) => {
                      if (formInstance.current) formInstance.current.clientIdEdited = true;
                      setClientId(e.target.value);
                    }}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="setup-client-secret">Client secret</Label>
                  <Input
                    id="setup-client-secret"
                    type="password"
                    value={clientSecret}
                    onChange={(e) => setClientSecret(e.target.value)}
                  />
                </div>
                {formError && <p className="text-sm text-destructive">{formError}</p>}
              </div>
              <div className="flex items-center justify-between gap-2">
                <Button variant="ghost" size="sm" onClick={backToCatalog}>
                  <IconArrowLeft size={14} /> Back
                </Button>
                <Button
                  size="sm"
                  className="btn-connector-save-client"
                  disabled={busy || !clientId.trim() || !clientSecret.trim()}
                  onClick={saveSetup}
                >
                  {busy ? "Saving…" : "Save"}
                </Button>
              </div>
            </>
          )}

          {view === "custom" && (
            <>
              <DialogHeader>
                <DialogTitle>Add custom connector</DialogTitle>
                <DialogDescription>
                  Define any OAuth2 API. The agent gets one authenticated
                  request tool scoped to the API base.
                </DialogDescription>
              </DialogHeader>
              <div className="space-y-3">
                {redirectBox(browserRedirect)}
                <div className="grid grid-cols-2 gap-2">
                  <div className="space-y-1.5">
                    <Label htmlFor="cc-kind">Slug</Label>
                    <Input
                      id="cc-kind"
                      placeholder="linear"
                      value={custom.kind}
                      onChange={(e) => cu("kind", e.target.value)}
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="cc-name">Display name</Label>
                    <Input
                      id="cc-name"
                      placeholder="Linear"
                      value={custom.display_name}
                      onChange={(e) => cu("display_name", e.target.value)}
                    />
                  </div>
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="cc-auth">Authorize URL</Label>
                  <Input
                    id="cc-auth"
                    placeholder="https://provider/oauth/authorize"
                    value={custom.authorize_url}
                    onChange={(e) => cu("authorize_url", e.target.value)}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="cc-token">Token URL</Label>
                  <Input
                    id="cc-token"
                    placeholder="https://provider/oauth/token"
                    value={custom.token_url}
                    onChange={(e) => cu("token_url", e.target.value)}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="cc-api">API base URL</Label>
                  <Input
                    id="cc-api"
                    placeholder="https://api.provider.com"
                    value={custom.api_base}
                    onChange={(e) => cu("api_base", e.target.value)}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="cc-scopes">Scopes (space/comma separated)</Label>
                  <Input
                    id="cc-scopes"
                    placeholder="read write"
                    value={custom.scopes}
                    onChange={(e) => cu("scopes", e.target.value)}
                  />
                </div>
                <label className="flex items-center gap-2 text-sm text-foreground">
                  <input
                    type="checkbox"
                    checked={custom.pkce}
                    onChange={(e) => cu("pkce", e.target.checked)}
                  />
                  Use PKCE
                </label>
                <div className="grid grid-cols-2 gap-2">
                  <div className="space-y-1.5">
                    <Label htmlFor="cc-cid">Client ID</Label>
                    <Input
                      id="cc-cid"
                      value={custom.client_id}
                      onChange={(e) => cu("client_id", e.target.value)}
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="cc-csec">Client secret</Label>
                    <Input
                      id="cc-csec"
                      type="password"
                      value={custom.client_secret}
                      onChange={(e) => cu("client_secret", e.target.value)}
                    />
                  </div>
                </div>
                {formError && <p className="text-sm text-destructive">{formError}</p>}
              </div>
              <div className="flex items-center justify-between gap-2">
                <Button variant="ghost" size="sm" onClick={backToCatalog}>
                  <IconArrowLeft size={14} /> Back
                </Button>
                <Button
                  size="sm"
                  className="btn-connector-save-custom"
                  disabled={
                    busy ||
                    !custom.kind.trim() ||
                    !custom.authorize_url.trim() ||
                    !custom.token_url.trim() ||
                    !custom.api_base.trim() ||
                    !custom.client_id.trim() ||
                    !custom.client_secret.trim()
                  }
                  onClick={saveCustom}
                >
                  {busy ? "Creating…" : "Create"}
                </Button>
              </div>
            </>
          )}
        </DialogContent>
      </Dialog>

      <Dialog
        open={disconnectConfirm !== null}
        onOpenChange={(next) => {
          if (!next) closeDisconnectConfirm();
        }}
      >
        <DialogContent className="connector-disconnect-dialog max-w-md">
          <DialogHeader>
            <DialogTitle>Disconnect {disconnectConfirm?.installation.label}?</DialogTitle>
            <DialogDescription>
              Disconnecting removes this saved authorization for your account. Bound agents will lose access to its tools.
            </DialogDescription>
          </DialogHeader>
          {disconnectConfirm?.impact.status === "loading" && (
            <p role="status" className="text-sm text-muted-foreground">
              Checking bound agents…
            </p>
          )}
          {disconnectConfirm?.impact.status === "ready" && (
            disconnectConfirm.impact.agents.length === 0 ? (
              <p className="text-sm text-muted-foreground">
                No agents are currently bound to this connector.
              </p>
            ) : (
              <div className="space-y-1.5 text-sm">
                <p className="font-medium text-foreground">Affected agents:</p>
                <ul className="max-h-48 space-y-1 overflow-y-auto rounded-lg border border-border px-3 py-2">
                  {disconnectConfirm.impact.agents.map((agent) => (
                    <li key={agent.id} className="flex items-center justify-between gap-2">
                      <span className="truncate text-foreground">{agent.name}</span>
                      {agent.archived && (
                        <span className="shrink-0 rounded bg-muted px-1.5 py-0.5 text-[11px] text-muted-foreground">
                          archived
                        </span>
                      )}
                    </li>
                  ))}
                </ul>
              </div>
            )
          )}
          {disconnectConfirm?.impact.status === "failed" && (
            <p role="status" className="rounded-lg border border-warn-border bg-warn-bg/40 px-3 py-2 text-xs text-warn-foreground">
              Could not load bound agents right now. Disconnecting may cause agents using this connection to lose access to its tools.
            </p>
          )}
          <DialogFooter>
            <Button
              type="button"
              variant="ghost"
              disabled={disconnectConfirm?.submitting}
              onClick={closeDisconnectConfirm}
            >
              Cancel
            </Button>
            <Button
              type="button"
              variant="destructive"
              className="btn-confirm-disconnect"
              disabled={disconnectConfirm?.submitting}
              onClick={() => void confirmDisconnect()}
            >
              {disconnectConfirm?.submitting ? "Disconnecting…" : "Disconnect"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
