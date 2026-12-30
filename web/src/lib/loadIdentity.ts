import { accountFetch as fetch } from "./accountFetch";
import { RequestDeadline } from "./requestDeadline";
import { invalidateBrowserLogin, useSessionStore, type Identity } from "../stores/sessionStore";

/** Ask who this browser is signed in as, and act on what the server says.
 *
 * Held in the store because two places need it — the account row's name and
 * the sidebar hiding the operator-only Monitor page (multi-tenancy.md §3, §8).
 *
 * It is also the app's token check. Three outcomes, and the difference matters:
 *
 *   - **200** → store the identity.
 *   - **401** → the token the browser held is no longer accepted (expired,
 *     revoked, the account disabled, or the machine came back with the session
 *     gone). Drop it, so the app shows the sign-in screen. Without this the
 *     token stays, every request 401s, and the page sits on an empty main view
 *     with no data — the "stuck, can't even sign out" state, which on a phone
 *     you cannot escape because the account menu is one tap away and this isn't.
 *   - **anything else / network error** → leave the token in place. The server
 *     may be briefly down (a restart), and a blip must not sign anyone out.
 *
 * Run on mount, on token change, and when the tab becomes visible again — the
 * last so a phone returning from the background re-checks rather than trusting
 * a session that may have lapsed while it slept.
 */
interface IdentityRead {
  accountGeneration: number;
  token: string;
  dispatchGeneration: string | null;
  promise: Promise<void>;
}

let inFlight: IdentityRead | null = null;
let latestRead: IdentityRead | null = null;

function canCommit(read: IdentityRead): boolean {
  const current = useSessionStore.getState();
  // A read sent before the first dispatch snapshot survives its arrival.
  return latestRead === read &&
    current.token === read.token &&
    current.accountGeneration === read.accountGeneration &&
    (current.dispatchGeneration === read.dispatchGeneration ||
      (read.dispatchGeneration === null && current.retiredDispatchGenerations.length === 0));
}

export async function loadIdentity(): Promise<void> {
  const { accountGeneration, token, dispatchGeneration, setIdentity } = useSessionStore.getState();
  if (!token) return;
  if (
    inFlight &&
    inFlight.accountGeneration === accountGeneration &&
    inFlight.token === token &&
    inFlight.dispatchGeneration === dispatchGeneration
  ) {
    return inFlight.promise;
  }
  const read: IdentityRead = {
    accountGeneration,
    token,
    dispatchGeneration,
    promise: Promise.resolve(),
  };
  read.promise = (async () => {
    const deadline = new RequestDeadline();
    try {
      const res = await deadline.wait(fetch(`${window.location.origin}/api/auth/identity`, {
        headers: { Authorization: `Bearer ${token}` },
        signal: deadline.signal,
      }));
      if (!res || !deadline.active || !canCommit(read)) return;
      if (res.status === 401) {
        // Timing out the wait cannot cancel a queued cross-tab transaction.
        await deadline.wait(invalidateBrowserLogin(() => deadline.active && canCommit(read)));
        return;
      }
      if (res.ok) {
        const identity = (await deadline.wait(res.json())) as Identity | null;
        if (identity && deadline.active && canCommit(read)) setIdentity(identity);
      }
    } catch {
      // Unreachable server (offline / mid-restart): keep the token, stay put.
    } finally {
      deadline.finish();
      if (inFlight === read) inFlight = null;
    }
  })();
  inFlight = read;
  latestRead = read;
  return read.promise;
}
