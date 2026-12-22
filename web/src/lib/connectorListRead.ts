import { useSessionStore } from "../stores/sessionStore";
import { unreadList, type ListReadState, type RefreshResult } from "./listState";
import { errorMessage } from "./utils";

export interface ConnectorAccount {
  token: string;
  accountGeneration: number;
}

interface Read {
  account: ConnectorAccount;
  controller: AbortController;
  timer: ReturnType<typeof setTimeout>;
  promise: Promise<RefreshResult>;
  finish: (result: RefreshResult) => void;
}

export interface ConnectorListReadOptions<T> {
  timeoutMessage: string;
  invalidMessage: string;
  fallbackErrorMessage: string;
  fetchRows: (token: string, signal: AbortSignal) => Promise<T[]>;
  commitRows: (rows: T[]) => void;
  setReadState: (patch: Partial<ListReadState>) => void;
  onAccountChange?: () => void;
  onServiceChange?: () => void;
}

/** Shared GET read lifecycle for Connector catalog and installation lists only:
 * coalescing, cancellation, 30s timeout, and stale/retired response filtering.
 * Domain mutation rules remain owned by each list module.
 */
export class ConnectorListRead<T> {
  private active: Read | null = null;
  private readonly options: ConnectorListReadOptions<T>;

  constructor(options: ConnectorListReadOptions<T>) {
    this.options = options;
    useSessionStore.subscribe((state, before) => {
      if (state.token !== before.token || state.accountGeneration !== before.accountGeneration) {
        this.options.onAccountChange?.();
        this.retire({ state: "obsolete" });
        this.options.setReadState(unreadList());
      } else if (state.dispatchGeneration !== before.dispatchGeneration) {
        this.options.onServiceChange?.();
        if (this.active) {
          this.retire({ state: "pending" });
          void this.refresh();
        }
      }
    });
  }

  account(): ConnectorAccount {
    const { token, accountGeneration } = useSessionStore.getState();
    return { token, accountGeneration };
  }

  isCurrent(account: ConnectorAccount): boolean {
    const state = useSessionStore.getState();
    return !!account.token && account.token === state.token && account.accountGeneration === state.accountGeneration;
  }

  retire(result: RefreshResult): void {
    const read = this.active;
    if (!read) return;
    this.active = null;
    clearTimeout(read.timer);
    read.controller.abort();
    read.finish(result);
  }

  confirm(): Promise<RefreshResult> {
    this.retire({ state: "pending" });
    return this.refresh();
  }

  refresh(): Promise<RefreshResult> {
    const account = this.account();
    if (!account.token) return Promise.resolve({ state: "obsolete" });
    if (this.active) return this.active.promise;
    let finish!: Read["finish"];
    const promise = new Promise<RefreshResult>((resolve) => {
      finish = resolve;
    });
    const read: Read = {
      account,
      controller: new AbortController(),
      promise,
      finish,
      timer: setTimeout(() => this.fail(read, new Error(this.options.timeoutMessage)), 30_000),
    };
    this.active = read;
    this.options.setReadState({ loading: true, stale: true, error: null });
    void this.options.fetchRows(account.token, read.controller.signal).then(
      (rows) => {
        if (this.active !== read || !this.isCurrent(account)) return;
        if (!Array.isArray(rows)) {
          this.fail(read, new Error(this.options.invalidMessage));
          return;
        }
        this.options.commitRows(rows);
        this.retire({ state: "applied" });
        this.options.setReadState({ loaded: true, loading: false, stale: false, error: null });
      },
      (error) => this.fail(read, error),
    );
    return promise;
  }

  private fail(read: Read, error: unknown): void {
    if (this.active !== read) return;
    const message = errorMessage(error, this.options.fallbackErrorMessage);
    this.retire({ state: "failed", message });
    this.options.setReadState({ loading: false, stale: true, error: message });
  }
}
