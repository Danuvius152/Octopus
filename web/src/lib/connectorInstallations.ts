import { ConnectorHttpError, deleteInstallation, fetchInstallations } from "../api/connectors";
import type { ConnectorInstallationInfo } from "../api";
import { useSessionStore } from "../stores/sessionStore";
import { ConnectorListRead, type ConnectorAccount } from "./connectorListRead";
import type { RefreshResult } from "./listState";

export function rotationUnconfirmed(row: ConnectorInstallationInfo): boolean {
  return row.kind === "github" && row.last_refresh_error_code === "github_rotation_unconfirmed";
}

export function installationWarning(row: ConnectorInstallationInfo): string | null {
  if (rotationUnconfirmed(row)) return "Rotation unconfirmed";
  return row.needs_reconnect ? "needs reconnect" : null;
}

/** Owns installation observations; Zustand is the only installation array.
 * A confirmed write retires every overlapping read, including reads started
 * while the write was pending. Independent DELETE receipts remain applicable.
 */
class ConnectorInstallations {
  private readonly reads: ConnectorListRead<ConnectorInstallationInfo>;

  constructor() {
    this.reads = new ConnectorListRead<ConnectorInstallationInfo>({
      timeoutMessage: "Connection list timed out after 30 seconds",
      invalidMessage: "Invalid connection list response",
      fallbackErrorMessage: "Could not load connections",
      fetchRows: fetchInstallations,
      commitRows: (rows) => {
        useSessionStore.setState({ connectorInstallations: rows });
      },
      setReadState: (patch) => {
        useSessionStore.setState((state) => ({ connectorRead: { ...state.connectorRead, ...patch } }));
      },
    });
  }

  refresh(): Promise<RefreshResult> {
    return this.reads.refresh();
  }

  connectionCompleted(account: ConnectorAccount): Promise<RefreshResult> {
    if (!this.reads.isCurrent(account)) return Promise.resolve({ state: "obsolete" });
    return this.confirm();
  }

  /** Earlier reads can predate a completed login, rotation or missed socket event. */
  confirm(): Promise<RefreshResult> {
    return this.reads.confirm();
  }

  async disconnect(id: string): Promise<void> {
    const account = this.reads.account();
    try {
      await deleteInstallation(account.token, id);
    } catch (error) {
      if (this.reads.isCurrent(account) && !(error instanceof ConnectorHttpError && (error.status === 401 || error.status === 403))) {
        void this.reads.confirm();
      }
      throw error;
    }
    this.removed(account, (row) => row.id === id);
  }
  definitionRemoved(kind: string, account: ConnectorAccount, replaced = false): void {
    if (replaced) {
      // A recreated definition can already own new installations. Confirm
      // current facts without applying the old definition's cascade locally.
      if (!this.reads.isCurrent(account)) return;
      void this.reads.confirm();
      return;
    }
    this.removed(account, (row) => row.kind === kind);
  }
  private removed(account: ConnectorAccount, matches: (row: ConnectorInstallationInfo) => boolean): void {
    if (!this.reads.isCurrent(account)) return;
    this.reads.retire({ state: "pending" });
    useSessionStore.setState((state) => ({ connectorInstallations: state.connectorInstallations.filter((row) => !matches(row)) }));
    // Confirm the rest of the list too: the retired GET may have contained a
    // newly connected account which must not be lost with that observation.
    void this.reads.refresh();
  }
}

export const connectorInstallations = new ConnectorInstallations();
