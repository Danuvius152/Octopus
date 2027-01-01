import { cancelConnectorOAuth, ConnectorLoginCapacityError, pollConnectorOAuth, startConnectorOAuth } from "../api/connectors";
import type { ConnectorOAuthStatusResponse } from "../api";
import { connectorCatalog } from "./connectorCatalog";
import { connectorInstallations } from "./connectorInstallations";
import { isBuiltinConnectorKind, validateConnectorAuthorizeUrl } from "./externalUrls";
import { useSessionStore } from "../stores/sessionStore";

export type ConnectorOAuthFlow =
  | { kind: "idle" }
  | { kind: "starting" }
  | { kind: "waiting"; authorizeUrl: string }
  | { kind: "cancelling" }
  | { kind: "confirming" }
  | { kind: "error"; message: string };

/** One login owns its original credentials and late receipts, beyond its view. */
export class ConnectorOAuthOperation {
  private readonly account;
  private attached = true;
  private readonly stopping = new AbortController();
  private readonly unsubscribe: () => void;
  private readonly update: (flow: ConnectorOAuthFlow) => void;
  private readonly close: () => void;

  constructor(
    update: (flow: ConnectorOAuthFlow) => void,
    close: () => void,
  ) {
    const { token, accountGeneration, dispatchGeneration } = useSessionStore.getState();
    this.account = { token, accountGeneration, dispatchGeneration };
    this.update = update;
    this.close = close;
    this.unsubscribe = useSessionStore.subscribe((state) => {
      if (state.accountGeneration !== this.account.accountGeneration
        || state.token !== this.account.token) {
        this.retire();
        this.close();
        return;
      }
      if (this.account.dispatchGeneration === null && state.retiredDispatchGenerations.length > 0) {
        this.retire();
        this.close();
        return;
      }
      if (state.dispatchGeneration !== this.account.dispatchGeneration) {
        if (this.account.dispatchGeneration === null
          && state.retiredDispatchGenerations.length === 0
          && state.dispatchGeneration !== null) {
          this.account.dispatchGeneration = state.dispatchGeneration;
          return;
        }
        this.retire();
        this.close();
      }
    });
  }

  /** Irreversible: re-opening the view cannot reattach this operation. */
  retire() {
    this.attached = false;
    this.unsubscribe();
    this.cancel();
  }

  cancel() {
    if (this.attached) this.update({ kind: "cancelling" });
    this.stopping.abort();
  }

  private async terminal(result: ConnectorOAuthStatusResponse, cancelledMessage?: string) {
    // An error may also represent a lost local save acknowledgment.
    if (result.status === "success" || result.status === "error") {
      if (this.attached) this.update({ kind: "confirming" });
      await connectorInstallations.connectionCompleted(this.account);
    }
    if (!this.attached) return;
    if (result.status === "success" || result.status === "cancelled" && this.stopping.signal.aborted) this.close();
    else this.update({ kind: "error", message: cancelledMessage || result.message || "Sign-in failed; inspect your connections before trying again." });
  }

  async start(kind: string, installationId?: string) {
    this.update({ kind: "starting" });
    let loginKnown = false;
    try {
      // Do not abort this await when the view retires: it may yield the only ID.
      const started = await startConnectorOAuth(this.account.token, kind, { installation_id: installationId });
      if (typeof started?.login_id !== "string" || !started.login_id.trim()) {
        throw new Error("Invalid OAuth start response");
      }
      loginKnown = true;
      if (!this.stopping.signal.aborted) {
        let configuredAuthorizeUrl = useSessionStore
          .getState()
          .connectorCatalog.find((entry) => entry.kind === kind)?.authorize_url;
        let catalogLookupFailed = false;
        if (!isBuiltinConnectorKind(kind) && configuredAuthorizeUrl === undefined) {
          await new Promise<void>((resolve) => {
            const abort = () => {
              this.stopping.signal.removeEventListener("abort", abort);
              resolve();
            };
            this.stopping.signal.addEventListener("abort", abort, { once: true });
            void connectorCatalog.refresh().then(
              () => {
                this.stopping.signal.removeEventListener("abort", abort);
                resolve();
              },
              () => {
                this.stopping.signal.removeEventListener("abort", abort);
                resolve();
              },
            );
          });
          configuredAuthorizeUrl = useSessionStore
            .getState()
            .connectorCatalog.find((entry) => entry.kind === kind)?.authorize_url;
          catalogLookupFailed = configuredAuthorizeUrl === undefined;
        }
        if (!this.stopping.signal.aborted) {
          const safeUrl = validateConnectorAuthorizeUrl(kind, started.authorize_url, configuredAuthorizeUrl);
          if (!safeUrl) {
            const result = await cancelConnectorOAuth(this.account.token, started.login_id);
            await this.terminal(
              result,
              catalogLookupFailed
                ? "Could not verify sign-in URL against connector catalog. Local connection cancelled; refresh catalog and try again."
                : "Invalid sign-in URL returned by server. Local connection cancelled; close or try again.",
            );
            return;
          }
          // With noopener a successful open can also return null.
          window.open(safeUrl, "_blank", "noopener,noreferrer");
          this.update({ kind: "waiting", authorizeUrl: safeUrl });
        }
      }
      const deadline = Date.now() + 5 * 60 * 1000;
      while (!this.stopping.signal.aborted && Date.now() < deadline) {
        await new Promise<void>((resolve) => {
          const finish = () => { clearTimeout(timer); this.stopping.signal.removeEventListener("abort", finish); resolve(); };
          const timer = setTimeout(finish, 1500);
          this.stopping.signal.addEventListener("abort", finish, { once: true });
        });
        if (this.stopping.signal.aborted || Date.now() >= deadline) break;
        try {
          const result = await pollConnectorOAuth(this.account.token, started.login_id, this.stopping.signal);
          if (result.status === "success" || result.status === "error" || result.status === "cancelled") {
            await this.terminal(result);
            return;
          }
        } catch {
          // A failed read does not settle the login; keep the original deadline.
        }
      }
      const result = await cancelConnectorOAuth(this.account.token, started.login_id);
      await this.terminal(result, result.status === "cancelled" && !this.stopping.signal.aborted
        ? "Timed out waiting for sign-in. Local connection cancelled; remote authorization is unchanged." : undefined);
    } catch (error) {
      if (!loginKnown && error instanceof ConnectorLoginCapacityError) {
        if (this.attached) this.update({ kind: "error", message: error.message });
        return;
      }
      if (this.attached) this.update({ kind: "error", message: `Connection outcome is unknown: ${(error as Error).message}. Inspect connections before starting again.` });
      if (loginKnown) await connectorInstallations.connectionCompleted(this.account);
    } finally {
      this.unsubscribe();
    }
  }
}
