import { ConnectorHttpError, createCustomConnector, deleteCustomConnector, fetchCatalog, setOAuthClient } from "../api/connectors";
import type { ConnectorCatalogEntry, CustomConnectorCreateRequest } from "../api";
import { useSessionStore } from "../stores/sessionStore";
import { connectorInstallations } from "./connectorInstallations";
import { ConnectorListRead, type ConnectorAccount } from "./connectorListRead";
import type { RefreshResult } from "./listState";

/** Publishes catalog observations; Zustand owns the only catalog array.
 * Accepted reads and writes replace the observation used by write receipts.
 * A confirmed mutation retires every overlapping GET before one confirmation.
 */
class ConnectorCatalog {
  private readonly reads: ConnectorListRead<ConnectorCatalogEntry>;
  private observation = {};
  // Only in-flight removals need identity beyond the catalog observation:
  // a later same-slug creation can replace their target before they reply.
  private removals = new Set<{ kind: string; replaced: boolean }>();

  constructor() {
    this.reads = new ConnectorListRead<ConnectorCatalogEntry>({
      timeoutMessage: "Connector catalog timed out after 30 seconds",
      invalidMessage: "Invalid connector catalog response",
      fallbackErrorMessage: "Could not load connector catalog",
      fetchRows: fetchCatalog,
      commitRows: (rows) => {
        this.observation = {};
        useSessionStore.setState({ connectorCatalog: rows });
      },
      setReadState: (patch) => {
        useSessionStore.setState((state) => ({ connectorCatalogRead: { ...state.connectorCatalogRead, ...patch } }));
      },
      onAccountChange: () => {
        this.observation = {};
        this.removals.clear();
      },
      onServiceChange: () => {
        this.observation = {};
      },
    });
  }

  refresh(): Promise<RefreshResult> {
    return this.reads.refresh();
  }
  private changed(account: ConnectorAccount, publish: boolean, apply: (rows: ConnectorCatalogEntry[]) => ConnectorCatalogEntry[]): void {
    if (!this.reads.isCurrent(account)) return;
    this.reads.retire({ state: "pending" });
    this.observation = {};
    if (publish) useSessionStore.setState((state) => ({ connectorCatalog: apply(state.connectorCatalog) }));
    // Synchronization has its own read state; a failure cannot undo this write
    // or cause the caller to replay it. No failed read retries itself.
    void this.reads.refresh();
  }
  async create(body: CustomConnectorCreateRequest): Promise<void> {
    const account = this.reads.account(), observation = this.observation;
    const kind = body.kind.trim().toLowerCase();
    const entry = await createCustomConnector(account.token, body, () => {
      if (!this.reads.isCurrent(account)) return;
      for (const removal of this.removals) {
        if (removal.kind === kind) removal.replaced = true;
      }
    });
    this.changed(account, observation === this.observation, (rows) => rows.some((row) => row.kind === entry.kind)
      ? rows.map((row) => row.kind === entry.kind ? entry : row) : [...rows, entry]);
  }
  async configure(kind: string, clientId: string, clientSecret: string): Promise<void> {
    const account = this.reads.account(), observation = this.observation;
    const info = await setOAuthClient(account.token, kind, clientId, clientSecret);
    this.changed(account, observation === this.observation, (rows) => rows.map((row) => row.kind === kind ? { ...row, available: info.configured } : row));
  }
  async remove(kind: string, version?: string): Promise<void> {
    const account = this.reads.account();
    const removal = { kind, replaced: false };
    this.removals.add(removal);
    try {
      await deleteCustomConnector(account.token, kind, version);
      // Independent targets still apply. Creation headers retire same-slug
      // removals pending at that confirmation, never DELETEs begun after it.
      this.changed(account, !removal.replaced, (rows) => rows.filter((row) => row.kind !== kind));
      connectorInstallations.definitionRemoved(kind, account, removal.replaced);
    } catch (error) {
      if (this.reads.isCurrent(account) && !(error instanceof ConnectorHttpError && error.status === 403)) {
        void this.reads.refresh();
        if (!(error instanceof ConnectorHttpError && (error.status === 401 || error.status === 409))) {
          void connectorInstallations.confirm();
        }
      }
      throw error;
    } finally {
      this.removals.delete(removal);
    }
  }
}

export const connectorCatalog = new ConnectorCatalog();
